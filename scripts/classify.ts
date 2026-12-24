// Classifier I/O for issue_eval.py: stdin {provider, model, contexts}, stdout [{answers, stopReason, usage}] in order.
import { json } from "node:stream/consumers";
import { createRuntime } from "../agent-runner/runtime.ts";

const { provider, model, contexts } = await json(process.stdin) as any;
const runtime = await createRuntime();
try {
  const classifier = runtime.getModelOfType("classifier", provider, model);
  if (!classifier) throw new Error(`Unknown classifier ${provider}/${model}`);
  const results: unknown[] = [];
  let next = 0;
  await Promise.all(Array.from({ length: 4 }, async () => {
    while (next < contexts.length) {
      const i = next++;
      const { answers, stopReason, usage } = await runtime.classify(classifier, contexts[i], { signal: AbortSignal.timeout(60_000) });
      results[i] = { answers, stopReason, usage };
    }
  }));
  process.stdout.write(JSON.stringify(results) + "\n");
} finally {
  await runtime.dispose();
}
