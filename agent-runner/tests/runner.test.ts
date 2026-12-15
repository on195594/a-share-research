import assert from "node:assert/strict";
import { spawn } from "node:child_process";
import { once } from "node:events";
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
import type * as Responses from "@earendil-works/pi-ai/api/openai-responses-shared";
import type { McpClient } from "@earendil-works/pi-mcp";
import type * as McpTesting from "@earendil-works/pi-mcp/testing";
import { runCapital } from "../capital.ts";
import { withWorker } from "../main.ts";
import { readProfile, sha256 } from "../profile.ts";
import type { Profile } from "../profile.ts";
import { researchSampling, runResearch } from "../research.ts";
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
  capital_decision_attempts: 4 };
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
const researchTools = {
  stage_tools: {
    explore: { evidence, submit: "submit_draft" },
    compose: { evidence: [], submit: "submit_draft" },
    review: { evidence: [], submit: "review_decide" },
    repair: { evidence: ["calculate", "macro"], submit: "submit_patch", fallback_submit: "submit_draft" },
  },
  compute_tools: ["calculate"],
};
const review = { status: "review",
  system_prompt: "reviewer instructions", prompt: "review material program value" };
const repair = { status: "repair",
  system_prompt: "repair instructions", prompt: "resolve this issue answer[0] refreshed material program value" };
const done = { status: "complete", problems: [] };
const rejected = { error: "field rejected" };

interface Request { model: string; messages: Message[]; tools: string[] }
type Turn = string[] | { text: string } | { truncated: string[] | string; model?: string }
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
      ? content.map((name, i) => pi.ai.fauxToolCall(name, {}, { id: `c${requests.length}-${i}` }))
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
  replay?: boolean; auditError?: boolean; budget?: number; remainingMs?: number; memory?: boolean; context?: JsonObject;
  profile?: Profile; toolNames?: string[];
};

type RpcRequest = { id?: number; method: string; params?: any };
const discovery = { supportedVersions: ["2026-07-28"], capabilities: { tools: {}, resources: {} } };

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
    if (method === "server/discover") {
      result = discovery;
    } else if (method === "resources/read") {
      assert.equal(params.uri, "research://run/context");
      result = { contents: [{ uri: params.uri, text: JSON.stringify({ run_id: 1, question: "initial question",
        system_prompt: "author instructions", prompt: "initial question initial material", output_schema: "test report fields",
        remaining_ms: options.remainingMs ?? 60_000, effective_model_call_limit: options.budget ?? 30, mode: options.replay ? "replay" : "run",
        profile_sha256: (options.profile ?? profile).sha256, ...researchTools, ...options.context }) }] };
    } else if (method === "tools/list") {
      result = { tools: (options.toolNames ?? [...controls, ...(options.replay ? [] : evidence)]).map(name =>
        ({ name, description: name, inputSchema: { type: "object", properties: {} } })) };
    } else if (method === "research/acquisition_stop") {
      events.push(params.reason);
      result = {};
    } else if (method === "research/model_error") {
      modelErrors.push({ kind: params.kind });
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
    const client = new pi.mcp.McpClient({ name: "a-share-agent-runner", version: "0.1.0", protocol: "2026-07-28",
      requestTimeoutMs: 60_000 });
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
  const declarations = ["submit_draft", ...evidence].map(name => ({
    name, description: name, parameters: { type: "object" as const, properties: {} },
    constrainedSampling: { type: "json_schema" as const, strict: "prefer" as const },
  }));
  assert.deepEqual(system, pi.ai.createInitialSystemMessage("author instructions", declarations));
  assert.deepEqual(pi.ai.getCurrentTools(w.requests[0].messages), declarations);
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
  for (const request of w.requests) {
    for (const tool of pi.ai.getCurrentTools(request.messages)) {
      assert.deepEqual(tool.constrainedSampling, { type: "json_schema", strict: "prefer" }, tool.name);
    }
  }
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

test("worker-advertised tool names drive evidence budgets, review, and the hidden rewrite fallback", async () => {
  const toolNames = ["fetch_fact", "compute_fact", "send_first", "send_patch", "send_full", "decide", "record_call"];
  const stage_tools = {
    explore: { evidence: ["fetch_fact", "compute_fact"], submit: "send_first" },
    compose: { evidence: [], submit: "send_first" },
    review: { evidence: [], submit: "decide" },
    repair: { evidence: [], submit: "send_patch", fallback_submit: "send_full" },
  };
  const w = worker([["fetch_fact"], ["compute_fact", "send_first"], ["send_patch"], ["send_full"], ["decide"]],
    name => {
      if (name === "send_first") return repair;
      if (name === "send_patch") return rejected;
      if (name === "send_full") return review;
      if (name === "decide") return done;
      return { charged: true, evidence_delta: 1 };
    }, { toolNames, context: { stage_tools, compute_tools: ["compute_fact"] },
      profile: { ...profile, limits: { ...profile.limits, fetch_calls: 1 } } });
  await w.run();
  assert.deepEqual(w.requests.map(r => r.tools), [
    ["compute_fact", "fetch_fact", "send_first"], ["compute_fact", "send_first"],
    ["send_patch"], ["send_full"], ["decide"],
  ]);
  assert.match(JSON.stringify(w.requests[3].messages.at(-1)), /请用 send_full 提交一份完整修订稿/);
});

test("repair retries the patch when the worker supplies no fallback", async () => {
  const stage_tools = { ...researchTools.stage_tools, repair: { evidence: [], submit: "submit_patch" } };
  let patches = 0;
  const w = worker([["submit_draft"], ["submit_patch"], ["submit_patch"], ["review_decide"]], name => {
    if (name === "submit_draft") return repair;
    if (name === "submit_patch") return patches++ ? review : rejected;
    return done;
  }, { context: { stage_tools } });
  await w.run();
  assert.deepEqual(w.requests.slice(1).map(r => r.tools), [["submit_patch"], ["submit_patch"], ["review_decide"]]);
});

test("malformed stage and compute tools reject the research context before the first call", async () => {
  const invalid: JsonObject[] = [
    { stage_tools: { ...researchTools.stage_tools, repair: { evidence: [], submit: "send_patch", fallback_submit: 42 } } },
    { compute_tools: [42] },
  ];
  for (const context of invalid) {
    const w = worker([], () => done, { context });
    await assert.rejects(w.run, { code: 2 });
    assert.equal(w.requests.length, 0);
  }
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

test("truncated evidence tools produce native errors without consuming an acquisition or stale round", async () => {
  const w = worker([["macro"], { truncated: ["macro", "submit_draft"] }, ["macro"], ["submit_draft"]], name =>
    name === "macro" ? { result: "cached evidence", charged: false, evidence_delta: 0 } : done,
    { profile: { ...profile, limits: { ...profile.limits, acquisition_rounds: 2 } }, memory: true });
  await w.run();
  assert.deepEqual(w.audits.map(a => [a.stop_reason, a.error_kind]),
    [["toolUse", null], ["length", null], ["toolUse", null], ["toolUse", null]]);
  assert.deepEqual((w.audits[1].response as JsonObject).content,
    w.requests[2].messages.findLast(m => m.role === "assistant")!.content);
  assert.deepEqual(w.requests[2].tools, w.requests[0].tools);
  assertTruncationRetry(w.requests[2], ["macro", "submit_draft"]);
  assert.deepEqual(w.requests[3].tools, ["submit_draft"]);
  assert.deepEqual(w.events.filter(e => !["record_call", "audit settled"].includes(e)),
    ["macro", "macro", "no_new_evidence", "submit_draft", "closed"]);
  assert.deepEqual(w.modelErrors, []);
});

test("each research ask can recover one truncated submission, including a patch and successive reviewer asks", async () => {
  const turns = ["submit_draft", "review_decide", "submit_patch", "review_decide"]
    .flatMap((name): Turn[] => [{ truncated: [name] }, [name]]);
  const receipts = [review, repair, review, done];
  const w = worker(turns, () => receipts.shift()!, { memory: true });
  await w.run();
  for (const [i, submit] of ["submit_draft", "review_decide", "submit_patch", "review_decide"].entries()) {
    const first = w.requests[2 * i], retry = w.requests[2 * i + 1];
    assert.deepEqual(first.messages.map(m => m.role), ["system", "user"]);
    assertTruncationRetry(retry, [submit]);
    assert.deepEqual(retry.tools, first.tools);
  }
  assert.deepEqual(w.events.filter(e => !["record_call", "audit settled"].includes(e)),
    ["submit_draft", "review_decide", "submit_patch", "review_decide", "closed"]);
});

test("a truncated review decision counts toward the review format correction limit", async () => {
  const w = worker([["submit_draft"], { truncated: ["review_decide"] }, ["review_decide"]],
    name => name === "submit_draft" ? review : rejected, { replay: true, memory: true });
  await w.run();
  assert.deepEqual(w.audits.map(a => [a.step, a.stop_reason]),
    [["compose", "toolUse"], ["review", "length"], ["review", "toolUse"]]);
  assertTruncationRetry(w.requests[2], ["review_decide"]);
  assert.deepEqual(w.events.filter(e => !["record_call", "audit settled"].includes(e)), ["submit_draft", "review_decide", "closed"]);
});

test("research reports terminal length for a second truncation, text alone, or an exhausted call budget", async () => {
  const cut = { truncated: ["submit_draft"] };
  for (const [turns, budget] of [
    [[cut, cut], 3], [[{ truncated: "unfinished text" }], 2], [[cut], 1],
  ] as [Turn[], number][]) {
    const w = worker(turns, () => done, { budget, replay: true, memory: true });
    await assert.rejects(w.run, incomplete);
    assert.equal(w.requests.length, turns.length);
    assert.deepEqual(w.audits.map(a => [a.stop_reason, a.error_kind]),
      turns.map((_, i) => ["length", i === turns.length - 1 ? incomplete.message : null]));
    assert.deepEqual(w.modelErrors, [{ kind: incomplete.message }]);
    assert.equal(w.audits.at(-1)!.response, null);
    assert.deepEqual(w.events.filter(e => !["record_call", "audit settled"].includes(e)), ["research/model_error", "closed"]);
  }
});

test("a truncated response from the wrong model is rejected before recovery", async () => {
  const w = worker([{ truncated: ["submit_draft"], model: "unexpected-model" }], () => done, { memory: true });
  await assert.rejects(w.run, { code: 3, message: "invalid_output" });
  assert.equal(w.requests.length, 1);
  const [audit] = w.audits;
  assert.deepEqual([audit.stop_reason, audit.error_kind, audit.response], ["length", "invalid_output", null]);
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

test("research verifies run and profile identity and requires non-empty worker instructions", async () => {
  for (const context of [{ system_prompt: "" }, { run_id: 2 }, { profile_sha256: "unexpected" }] as JsonObject[]) {
    const w = worker([], () => done, { context, memory: true });
    await assert.rejects(w.run, { code: 2 });
    assert.equal(w.requests.length, 0);
  }
  const receipt = worker([["submit_draft"]], () => ({ ...review, system_prompt: undefined }), { memory: true });
  await assert.rejects(receipt.run, { code: 1 });
  assert.deepEqual(receipt.events, ["record_call", "audit settled", "submit_draft", "closed"]);
});

const capitalContext = "capital://task/context";
const task = { task_id: 1,
  system_prompt: "capital instructions", prompt: "frozen materials", profile_sha256: profile.sha256,
  max_attempts: 4, remaining_ms: 60_000 };

function capitalWorker(turns: Turn[], {
  context = task,
  rejectFirstSubmit = false,
  evaluateReply = (() => ({ legs: [], comparison: {} })) as (callNumber: number) => object,
  auditError = false,
} = {}) {
  const events: string[] = [], requests: Request[] = [], audits: JsonObject[] = [];
  const tools = ["record_call", "evaluate_legs", "submit_proposal"];
  let attempt = 0, submissions = 0, evaluations = 0;
  async function respond({ id, method, params }: RpcRequest) {
    if (id === undefined) return;
    let result;
    if (method === "server/discover") {
      result = discovery;
    } else if (method === "resources/read") {
      assert.equal(params.uri, capitalContext);
      events.push(params.uri);
      result = { contents: [{ uri: params.uri, text: JSON.stringify(context) }] };
    } else if (method === "tools/list") {
      result = { tools: tools.map(name => ({ name, description: name,
        inputSchema: { type: "object", properties: {}, additionalProperties: false } })) };
    } else {
      assert.equal(method, "tools/call");
      const name = params.name;
      events.push(name);
      let data;
      if (name === "record_call") {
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
  const work = (client: McpClient) => runCapital(client, pi, models, profile, fakeStream(turns, requests), 1);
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
  assert.deepEqual(w.requests[1].messages.slice(0, 2), w.requests[0].messages);
  assert.equal(w.requests[1].messages.at(-1)!.role, "toolResult");
  assert.deepEqual(w.audits.map(a => a.step), ["capital_decide", "capital_decide"]);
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

  // Once submit_proposal succeeds, sealed terminates the turn and prevents any trailing tool calls.
  const sealed = capitalWorker([["submit_proposal", "evaluate_legs", "submit_proposal"]]);
  await sealed.run();
  assert.equal(sealed.requests.length, 1);
  assert.deepEqual(sealed.events.filter(e => !["record_call", "audit settled"].includes(e)), [
    capitalContext,
    "submit_proposal",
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
  const rejected = capitalWorker([["submit_proposal"]], { auditError: true });
  await assert.rejects(rejected.run, { code: 1, message: "record_call failed" });
  assert.deepEqual(rejected.events, [capitalContext, "record_call", "audit settled", "closed"]);

  for (const invalid of [{ system_prompt: "" }, { task_id: 2 }, { profile_sha256: "unexpected" }]) {
    const w = capitalWorker([], { context: { ...task, ...invalid } });
    await assert.rejects(w.run, { code: 1, message: "Invalid capital task or frozen profile mismatch" });
    assert.deepEqual(w.events, [capitalContext, "closed"]);
  }
});

test("capital retries one truncated batch while an attempt remains and executes only its completed submission", async () => {
  const cut = { truncated: ["evaluate_legs", "submit_proposal"] };
  const w = capitalWorker([cut, ["submit_proposal"]], { context: { ...task, max_attempts: 2 } });
  await w.run();
  assert.deepEqual(w.audits.map(a => [a.stop_reason, a.error_kind]), [["length", null], ["toolUse", null]]);
  assertTruncationRetry(w.requests[1], cut.truncated);
  assert.deepEqual(w.events, [capitalContext, "record_call", "audit settled", "record_call", "audit settled", "submit_proposal", "closed"]);

  for (const [turns, max_attempts] of [
    [[cut, cut], 3], [[{ truncated: "unfinished text" }], 2], [[cut], 1],
  ] as [Turn[], number][]) {
    const terminal = capitalWorker(turns, { context: { ...task, max_attempts } });
    await assert.rejects(terminal.run, incomplete);
    assert.equal(terminal.requests.length, turns.length);
    assert.equal(terminal.audits.at(-1)!.response, null);
    assert.deepEqual(terminal.audits.map(a => [a.stop_reason, a.error_kind]),
      turns.map((_, i) => ["length", i === turns.length - 1 ? incomplete.message : null]));
    assert.deepEqual(terminal.events.filter(e => !["record_call", "audit settled"].includes(e)), [capitalContext, "closed"]);
  }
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
  assert.equal(resolved.reviewer!.model.id, "offline-review");
  assert.equal(resolved.reviewer!.model_source, "extension");
  assert.deepEqual(resolved.reviewer!.extension, { path: extension });

  // Audit records emitted during review carry the resolved extension source and path.
  const audits: JsonObject[] = [];
  const requests: Request[] = [];
  const events: string[] = [];
  const tools = [...controls, ...evidence];
  const runContext = {
    run_id: 1, mode: "run", effective_model_call_limit: 10, remaining_ms: 60_000,
    profile_sha256: extProfile.sha256, system_prompt: "author", prompt: "research", output_schema: "{}", ...researchTools,
  };
  await overPipe(async ({ id, method, params }) => {
    if (id === undefined) return;
    if (method === "server/discover") return { jsonrpc: "2.0", id, result: discovery };
    if (method === "resources/read") return { jsonrpc: "2.0", id, result: { contents: [{ uri: params.uri, text: JSON.stringify(runContext) }] } };
    if (method === "tools/list") return { jsonrpc: "2.0", id, result: { tools: tools.map(name => ({ name, description: name, inputSchema: { type: "object", properties: {}, additionalProperties: false } })) } };
    if (method === "tools/call") {
      const data = params.name === "record_call" ? (audits.push(params.arguments), { call_id: audits.length })
        : params.name === "submit_draft" ? review : done;
      return { jsonrpc: "2.0", id, result: { content: [{ type: "text", text: JSON.stringify(data) }], structuredContent: data, isError: false } };
    }
  }, client => runResearch(client, pi, resolved, extProfile, fakeStream([["submit_draft"], ["review_decide"]], requests), 1), events);
  const reviewAudit = audits.find(a => a.step === "review") as { identity: { model_source: string; extension: { path: string } } };
  assert.equal(reviewAudit.identity.model_source, "extension");
  assert.deepEqual(reviewAudit.identity.extension, { path: extension });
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
    if (method === "server/discover") return { jsonrpc: "2.0", id, result: discovery };
    if (method === "resources/read") {
      assert.equal(params.uri, capitalContext);
      const context = { ...task, profile_sha256: sha256(JSON.stringify(brokenReviewer)), max_attempts: limits.capital_decision_attempts + 1 };
      return { jsonrpc: "2.0", id, result: { contents: [{ uri: params.uri, text: JSON.stringify(context) }] } };
    }
    if (method === "tools/list") return { jsonrpc: "2.0", id, result: { tools: ["evaluate_legs", "submit_proposal", "record_call"]
      .map(name => ({ name, description: name, inputSchema: { type: "object", properties: {} } })) } };
    assert.fail(`Unexpected capital request ${method}`);
  };

  // A task over the attempt limit reaches the capital runner after author resolution, before any model call.
  const capitalLimit = await runCliWithMcp(
    ["capital", "--task-id", "1", "--profile", brokenReviewerPath],
    { PI_AGENT_DIR: cliDir, OPENAI_API_KEY: "offline-test" },
    capitalResponder,
  );
  assert.equal(capitalLimit.code, 4, capitalLimit.stderr);
  assert.match(capitalLimit.stderr, /attempt limit/i);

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

async function runCheck(profileArg: string, env: Record<string, string | undefined>) {
  const child = spawn(process.execPath, ["agent-runner/main.ts", "check", "--profile", profileArg], {
    stdio: ["ignore", "pipe", "pipe"],
    env: { PATH: process.env.PATH, PI_RUNTIME: pi.base, ...env },
  });
  let stdout = "", stderr = "";
  child.stdout.setEncoding("utf8").on("data", chunk => { stdout += chunk; });
  child.stderr.setEncoding("utf8").on("data", chunk => { stderr += chunk; });
  const [code] = await once(child, "close");
  return { code, stdout, stderr };
}

test("check resolves both roles with credentials and reports pi version and profile identity", async (t) => {
  const checkDir = await mkdtemp(join(tmpdir(), "pi-check-"));
  t.after(() => rm(checkDir, { recursive: true, force: true }));
  const ok = await runCheck(profilePath, { PI_AGENT_DIR: checkDir, OPENAI_API_KEY: "offline-test" });
  assert.equal(ok.code, 0, ok.stderr);
  assert.deepEqual(JSON.parse(ok.stdout), {
    pi_version: pi.version, profile_sha256: profile.sha256,
    roles: {
      author: { provider: "openai", model: "gpt-4o", reasoning: "medium", model_source: "catalog", extension: null },
      reviewer: { provider: "openai", model: "gpt-4o-mini", reasoning: "medium", model_source: "catalog", extension: null },
    },
  });

  const missingCreds = await runCheck(profilePath, { PI_AGENT_DIR: checkDir });
  assert.equal(missingCreds.code, 2);
  assert.equal(missingCreds.stdout, "");
  assert.match(missingCreds.stderr, /No configured credentials for author \(openai\/gpt-4o\)/);

  // Unlike capital, check also resolves the reviewer a research run needs.
  const brokenPath = join(checkDir, "broken-reviewer.json");
  const broken = JSON.parse(await readFile(profilePath, "utf8"));
  broken.roles.reviewer = { ...config, provider: "broken-provider", model: "no-such-reviewer" };
  await writeFile(brokenPath, JSON.stringify(broken));
  const badModel = await runCheck(brokenPath, { PI_AGENT_DIR: checkDir, OPENAI_API_KEY: "offline-test" });
  assert.equal(badModel.code, 2);
  assert.match(badModel.stderr, /reviewer/);
  assert.match(badModel.stderr, /broken-provider\/no-such-reviewer/);
});

test("check names the pi version and missing symbol when an internal build module moves", async (t) => {
  // A release whose coding-agent package keeps its public entry but lacks the dist/core files the runner falls back to.
  const release = await mkdtemp(join(tmpdir(), "pi-moved-"));
  t.after(() => rm(release, { recursive: true, force: true }));
  const scope = join(release, "node_modules/@earendil-works");
  const dist = join(scope, "pi-coding-agent/dist");
  await mkdir(join(dist, "core"), { recursive: true });
  for (const name of ["pi-agent-core", "pi-ai", "pi-mcp", "pi-schema"]) {
    await symlink(join(dirname(pi.base), name), join(scope, name), "dir");
  }
  const real = (file: string) => JSON.stringify(pathToFileURL(join(pi.base, "dist", file)).href);
  await writeFile(join(dist, "index.js"), `export * from ${real("index.js")};`);
  const env = { PI_RUNTIME: release, PI_AGENT_DIR: release, OPENAI_API_KEY: "offline-test" };

  const store = await runCheck(profilePath, env);
  assert.equal(store.code, 2);
  assert.match(store.stderr, new RegExp(`Incompatible pi ${pi.version.replaceAll(".", "\\.")}: FileModelsStore .*dist/core/models-store\\.js \\(ERR_MODULE_NOT_FOUND\\)`));

  // The loader is required only when PI_EXTENSION is configured, and then checked before any model resolves.
  await writeFile(join(dist, "core/models-store.js"), `export * from ${real("core/models-store.js")};`);
  assert.equal((await runCheck(profilePath, env)).code, 0);
  const loader = await runCheck(profilePath, { ...env, PI_EXTENSION: join(release, "provider.mjs") });
  assert.equal(loader.code, 2);
  assert.match(loader.stderr, /Incompatible pi .*: loadExtensions .*dist\/core\/extensions\/loader\.js/);
});

for (const kind of ["research", "capital"] as const) {
  test(`stateless MCP 2026-07-28 with the Python ${kind} session over stdio`, async () => {
    const workerDir = await mkdtemp(join(dir, kind));
    const child = spawn(".venv/bin/python", ["agent-runner/tests/stdio_worker.py", kind], {
      env: { PATH: process.env.PATH, DATA_DIR: workerDir, PYTHONPATH: process.cwd() },
      timeout: 20_000,
    });
    const exited = once(child, "close");
    let stderr = "";
    child.stderr.setEncoding("utf8").on("data", chunk => { stderr += chunk; });
    try {
      await withWorker(pi, child.stdout, child.stdin, async client => {
        assert.equal(client.protocolVersion, "2026-07-28");
        assert.equal(client.serverInfo?.name, kind === "research" ? "a-share-research" : "a-share-capital");
        const uri = kind === "research" ? "research://run/context" : "capital://task/context";
        assert.deepEqual((await client.listResources()).map(r => r.uri), [uri]);
        const [resource] = (await client.readResource(uri)).contents;
        assert.ok("text" in resource);
        const context = JSON.parse(resource.text);
        assert.equal(context[kind === "research" ? "run_id" : "task_id"], 1);
        assert.ok(context.system_prompt && context.prompt);
        const declared = await client.listTools();
        const names = declared.map(tool => tool.name);
        const { convertResponsesTools }: typeof Responses = await import(
          pathToFileURL(join(dirname(pi.base), "pi-ai/dist/api/openai-responses-shared.js")).href);
        const strictOf = (tools: Parameters<typeof convertResponsesTools>[0]) => Object.fromEntries(
          convertResponsesTools(tools, { supportsStrictMode: true }).map(tool => {
            assert.ok(tool.type === "function");
            return [tool.name, tool.strict];
          }));
        if (kind === "research") {
          const { explore, compose, review, repair } = context.stage_tools;
          assert.deepEqual(context.compute_tools, ["calculate", "valuation"]);
          assert.deepEqual(explore.evidence, names.filter(name => !controls.includes(name)).sort());
          assert.deepEqual([compose.evidence, review.evidence], [[], []]);
          assert.deepEqual([compose.submit, review.submit, repair.submit, repair.fallback_submit],
            [explore.submit, "review_decide", "submit_patch", explore.submit]);
          // pi 1.8.0 has no strict form for the submissions' object unions; valuation's free-form object would
          // be closed to {} and is rejected by Codex.
          const plain = ["submit_draft", "review_decide", "submit_patch", "valuation"];
          const strict = strictOf(declared.filter(tool => tool.name !== "record_call").map(tool => ({
            name: tool.name, description: tool.description ?? "", parameters: tool.inputSchema,
            ...researchSampling(tool.inputSchema),
          })));
          assert.deepEqual(strict, Object.fromEntries(names.filter(name => name !== "record_call")
            .map(name => [name, !plain.includes(name)])));
          const result = await client.callTool("calculate", {
            label: "经营现金流差额", operation: "difference",
            left: { ref: "T.op_cash", period: "2025-12-31" }, right: { ref: "T.op_cash", period: "2024-12-31" },
          });
          assert.ok(!result.isError);
          const [content] = result.content;
          assert.ok(content.type === "text");
          assert.equal(JSON.parse(content.text).result.values.result, "-309.42");
          await client.request("research/acquisition_stop", { reason: "round_limit" });
          await client.request("research/model_error", { kind: "incomplete:length" });
        } else {
          assert.deepEqual(names.sort(), ["evaluate_legs", "record_call", "submit_proposal"]);
          const capitalProfile = await readProfile("a_share_research/model_profile.json", pi.schema);
          const capitalModels = await resolveModels(pi, runtime, capitalProfile, { roles: ["author"] });
          const requests: Request[] = [];
          await assert.rejects(runCapital(client, pi, capitalModels, capitalProfile,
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
          const { holdings } = (submitWire.parameters as {
            properties: { holdings: { required: string[]; additionalProperties: boolean } };
          }).properties;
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
  // 1. Direct AbortSignal wiring for both runResearch and runCapital aborts active streams immediately.
  const researchAbort = new AbortController();
  const rRequests: Request[] = [];
  const rEvents: string[] = [];
  const rContext = {
    run_id: 1, mode: "run", effective_model_call_limit: 10, remaining_ms: 60_000,
    profile_sha256: profile.sha256, system_prompt: "author", prompt: "research", output_schema: "{}", ...researchTools,
  };
  const researchRun = overPipe(async ({ id, method, params }) => {
    if (id === undefined) return;
    if (method === "server/discover") return { jsonrpc: "2.0", id, result: discovery };
    if (method === "resources/read") return { jsonrpc: "2.0", id, result: { contents: [{ uri: params.uri, text: JSON.stringify(rContext) }] } };
    if (method === "tools/list") return { jsonrpc: "2.0", id, result: { tools: [...controls, ...evidence]
      .map(name => ({ name, description: name, inputSchema: { type: "object", properties: {} } })) } };
    if (method === "tools/call") return { jsonrpc: "2.0", id, result: { content: [{ type: "text", text: "{}" }], structuredContent: { call_id: 1 }, isError: false } };
    return { jsonrpc: "2.0", id, result: {} };
  }, client => runResearch(client, pi, models, profile, fakeStream([{ waitForAbort: true }], rRequests), 1, researchAbort.signal), rEvents);
  while (rRequests.length === 0) await setImmediate();
  researchAbort.abort();
  await assert.rejects(researchRun, { code: 143, message: "SIGTERM" });

  const capitalAbort = new AbortController();
  const cRequests: Request[] = [];
  const cEvents: string[] = [];
  const capitalTask = {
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
  }, client => runCapital(client, pi, models, profile, fakeStream([{ waitForAbort: true }], cRequests), 1, capitalAbort.signal), cEvents);
  while (cRequests.length === 0) await setImmediate();
  capitalAbort.abort();
  await assert.rejects(capitalRun, { code: 143, message: "SIGTERM" });

  // 2. End-to-end subprocess SIGTERM test against real PI_RUNTIME verifying main.ts drains settleCredentialWrites() & cleanupSessionResources().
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
    run_id: 1, mode: "run", effective_model_call_limit: 10, remaining_ms: 60_000,
    profile_sha256: profile.sha256, system_prompt: "author", prompt: "analyze", output_schema: "{}", ...researchTools,
  };

  const child = spawn(process.execPath, ["--import", pathToFileURL(preloadPath).href, "agent-runner/main.ts", "run", "--run-id", "1", "--profile", profilePath], {
    stdio: ["pipe", "pipe", "pipe"],
    env: {
      PATH: process.env.PATH,
      PI_RUNTIME: pi.base,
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

  // Wait until the child enters streamSimple, then send SIGTERM.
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

test("warm repair keeps the author prefix and tool delta across mechanical and post-review repairs", async () => {
  const warmRepair = {
    status: "repair", system_prompt: "cold repair instructions", prompt: "cold huge material",
    continuation_prompt: "fix issue answer[0] compact delta",
  };
  let decisions = 0;
  const w = worker([
    ["peers"], ["submit_draft"], ["submit_patch"], ["review_decide"], ["submit_patch"], ["review_decide"],
  ], name => {
    if (name === "peers") return { charged: true, evidence_delta: 1 };
    if (name === "submit_draft") return warmRepair;
    if (name === "submit_patch") return review;
    return decisions++ === 0 ? warmRepair : done;
  }, { memory: true });
  await w.run();
  assert.deepEqual(w.audits.map(a => a.step), ["explore", "explore", "repair", "review", "repair", "review"]);
  // Warm repair extends the explore prefix with compact toolResult {"status":"repair"} and a tool delta.
  assert.deepEqual(w.requests[2].messages.slice(0, w.requests[1].messages.length), w.requests[1].messages);
  assert.deepEqual(w.requests[4].messages.slice(0, w.requests[2].messages.length), w.requests[2].messages);
  assert.deepEqual(w.requests[2].tools, ["calculate", "macro", "submit_patch"]);
  assert.deepEqual(w.requests[4].tools, ["calculate", "macro", "submit_patch"]);
  const serializedWarm = JSON.stringify(w.requests[2].messages) + JSON.stringify(w.requests[4].messages);
  assert.doesNotMatch(serializedWarm, /cold huge material/);
  assert.match(serializedWarm, /fix issue answer\[0\] compact delta/);
  // Isolated reviews remain fresh standalone sessions on the reviewer role with zero author history.
  for (const idx of [3, 5]) {
    assert.deepEqual(w.requests[idx].messages.map(m => m.role), ["system", "user"]);
    assert.equal(w.requests[idx].model, "gpt-4o-mini");
    assert.doesNotMatch(JSON.stringify(w.requests[idx].messages), /initial material|author instructions|fix issue answer/);
  }
});

test("distinct repair role bypasses warm continuation and launches a cold repair agent", async () => {
  const splitProfile: Profile = {
    ...profile,
    roles: { ...profile.roles, reviewer: { ...config, model: "gpt-4o-mini" } },
    role_for: { ...profile.role_for, repair: "reviewer" },
  };
  const warmRepair = {
    status: "repair", system_prompt: "cold repair instructions", prompt: "cold repair material",
    continuation_prompt: "should be ignored when role_for.repair differs",
  };
  let patches = 0;
  const w = worker([["submit_draft"], ["submit_patch"], ["review_decide"]], name => {
    if (name === "submit_draft") return warmRepair;
    if (name === "submit_patch") return patches++ ? warmRepair : review;
    return done;
  }, { profile: splitProfile, memory: true });
  await w.run();
  assert.deepEqual(w.audits.map(a => a.step), ["explore", "repair", "review"]);
  assert.equal(w.requests[1].model, "gpt-4o-mini");
  assert.deepEqual(w.requests[1].messages.map(m => m.role), ["system", "user"]);
  assert.match(JSON.stringify(w.requests[1].messages), /cold repair material/);
  assert.doesNotMatch(JSON.stringify(w.requests[1].messages), /should be ignored/);
});

test("invalid submit_patch during warm repair falls back to submit_draft tool delta", async () => {
  const warmRepair = {
    status: "repair", system_prompt: "cold repair instructions", prompt: "cold huge material",
    continuation_prompt: "fix issue answer[0] compact delta",
  };
  let reviews = 0;
  const w = worker([
    ["submit_draft"], ["submit_patch"], ["submit_draft"], ["review_decide"],
  ], name => {
    if (name === "submit_draft") return reviews++ === 0 ? warmRepair : review;
    if (name === "submit_patch") return rejected;
    return done;
  }, { memory: true });
  await w.run();
  assert.deepEqual(w.audits.map(a => a.step), ["explore", "repair", "repair", "review"]);
  assert.deepEqual(w.requests[1].tools, ["calculate", "macro", "submit_patch"]);
  assert.deepEqual(w.requests[2].tools, ["calculate", "macro", "submit_draft"]);
  assert.match(JSON.stringify(w.requests[2].messages.at(-1)), /补丁无效，请用 submit_draft 提交一份完整修订稿/);
});

test("warm repair resets control to submit_patch and rewrite quota after a prior submit_draft fallback", async () => {
  const warmRepair = {
    status: "repair", system_prompt: "cold repair instructions", prompt: "cold huge material",
    continuation_prompt: "fix issue answer[0] compact delta",
  };
  let reviews = 0;
  let decisions = 0;
  const w = worker([
    ["submit_draft"],
    ["submit_patch"], ["submit_draft"], ["review_decide"],
    ["submit_patch"], ["submit_draft"], ["review_decide"],
  ], name => {
    if (name === "submit_draft") return reviews++ === 0 ? warmRepair : review;
    if (name === "submit_patch") return rejected;
    return decisions++ === 0 ? warmRepair : done;
  }, { memory: true });
  await w.run();
  assert.deepEqual(w.audits.map(a => a.step), ["explore", "repair", "repair", "review", "repair", "repair", "review"]);
  assert.deepEqual(w.requests[4].tools, ["calculate", "macro", "submit_patch"]);
  assert.deepEqual(w.requests[5].tools, ["calculate", "macro", "submit_draft"]);
});

test("warm repair exits without cold fallback when review_rounds or draft_call_reserve is exhausted", async () => {
  const warmRepair = {
    status: "repair", system_prompt: "cold repair instructions", prompt: "cold huge material",
    continuation_prompt: "fix issue answer[0] compact delta",
  };
  const roundLimited: Profile = {
    ...profile,
    limits: { ...profile.limits, review_rounds: 1 },
  };
  const byReviews = worker([
    ["submit_draft"], ["submit_patch"], ["review_decide"],
  ], name => {
    if (name === "submit_draft") return warmRepair;
    if (name === "submit_patch") return review;
    return warmRepair;
  }, { profile: roundLimited, memory: true });
  await byReviews.run();
  assert.deepEqual(byReviews.audits.map(a => a.step), ["explore", "repair", "review"]);

  // budget: 5 with draft_call_reserve: 4 spends 2 calls (peers + submit_draft), leaving 3 < 4.
  const byReserve = worker([
    ["peers"], ["submit_draft"],
  ], name => (name === "peers" ? { charged: true, evidence_delta: 1 } : warmRepair), { budget: 5, memory: true });
  await byReserve.run();
  assert.deepEqual(byReserve.audits.map(a => a.step), ["explore", "explore"]);
});
