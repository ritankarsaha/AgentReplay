import { createHash, randomUUID } from "node:crypto";
import { env } from "node:process";

const DEFAULT_ENDPOINT = "https://agentreplay-ingest.fly.dev";
const SPANS_PATH = "/v1/spans";
const DEFAULT_FLUSH_INTERVAL_MS = 5_000;
const DEFAULT_MAX_BATCH_SIZE = 100;
const DEFAULT_REQUEST_TIMEOUT_MS = 5_000;
const EXCLUDED_REQUEST_FIELDS = new Set([
  "extra_headers",
  "extra_query",
  "extra_body",
  "timeout",
]);

export type JsonRecord = Record<string, unknown>;
export type RedactFn = (payload: JsonRecord) => JsonRecord;

export interface Span {
  id: string;
  run_id: string;
  parent_id: string | null;
  type: string;
  name: string;
  input: JsonRecord;
  output: unknown;
  error: JsonRecord | null;
  started_at: string;
  duration_ms: number;
  fingerprint: string;
}

export interface InitOptions {
  apiKey?: string;
  projectId?: string;
  endpoint?: string;
  enabled?: boolean;
  agentVersion?: string;
  framework?: string;
  flushIntervalMs?: number;
  maxBatchSize?: number;
  redact?: RedactFn;
  fetch?: typeof globalThis.fetch;
}

interface RecorderState {
  apiKey?: string;
  projectId?: string;
  endpoint: string;
  enabled: boolean;
  agentVersion: string | null;
  framework: string | null;
  maxBatchSize: number;
  redact?: RedactFn;
  fetch: typeof globalThis.fetch;
  runId: string;
  spans: Span[];
  timer?: ReturnType<typeof setInterval>;
  flushPromise?: Promise<void>;
}

export interface AnthropicClientLike {
  messages: object;
}

export interface OpenAIClientLike {
  chat?: {
    completions?: object;
  };
  responses?: object;
}

let state: RecorderState | undefined;
const patchedMethods = new WeakMap<object, Set<string>>();

function isRecord(value: unknown): value is JsonRecord {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function cloneJson(value: unknown): unknown {
  const serialized = JSON.stringify(value);
  if (serialized === undefined) {
    return null;
  }
  return JSON.parse(serialized) as unknown;
}

function stableJson(value: unknown): string {
  if (Array.isArray(value)) {
    return `[${value.map(stableJson).join(",")}]`;
  }
  if (isRecord(value)) {
    const entries = Object.keys(value)
      .sort()
      .map((key) => `${JSON.stringify(key)}:${stableJson(value[key])}`);
    return `{${entries.join(",")}}`;
  }
  return JSON.stringify(value) ?? "null";
}

function fingerprint(payload: JsonRecord): string {
  return createHash("sha256").update(stableJson(payload)).digest("hex");
}

function requestPayload(value: unknown): JsonRecord {
  if (!isRecord(value)) {
    return {};
  }
  const cloned = cloneJson(value);
  if (!isRecord(cloned)) {
    return {};
  }
  return Object.fromEntries(
    Object.entries(cloned).filter(([key]) => !EXCLUDED_REQUEST_FIELDS.has(key)),
  );
}

function responsePayload(value: unknown, streaming: boolean): unknown {
  if (streaming) {
    return { streaming: true };
  }
  try {
    return cloneJson(value);
  } catch {
    console.warn("agentreplay: failed to serialize provider response");
    return null;
  }
}

function redactRecord(redact: RedactFn, payload: JsonRecord): JsonRecord {
  const result = cloneJson(redact(payload));
  if (!isRecord(result)) {
    throw new TypeError("redact callback must return a JSON object");
  }
  return result;
}

function errorPayload(error: unknown): JsonRecord {
  try {
    if (error instanceof Error) {
      return { type: error.name || "Error", message: error.message };
    }
    if (isRecord(error)) {
      const type = typeof error.name === "string" ? error.name : "Error";
      const message = typeof error.message === "string" ? error.message : String(error);
      return { type, message };
    }
    return { type: typeof error, message: String(error) };
  } catch {
    console.warn("agentreplay: failed to serialize provider error");
    return { type: "Error", message: "Unable to serialize provider error" };
  }
}

function recordSpan(
  recorder: RecorderState,
  name: string,
  input: JsonRecord,
  output: unknown,
  error: JsonRecord | null,
  startedAt: Date,
  durationMs: number,
): void {
  if (state !== recorder || !recorder.enabled) {
    return;
  }
  try {
    const spanInput = cloneJson(input);
    if (!isRecord(spanInput)) {
      throw new TypeError("span input must serialize to an object");
    }

    let recordedInput = spanInput;
    let spanOutput = output;
    if (recorder.redact) {
      recordedInput = redactRecord(recorder.redact, spanInput);
      if (isRecord(spanOutput)) {
        spanOutput = redactRecord(recorder.redact, spanOutput);
      }
    }

    recorder.spans.push({
      id: randomUUID(),
      run_id: recorder.runId,
      parent_id: null,
      type: "llm",
      name,
      input: recordedInput,
      output: spanOutput,
      error,
      started_at: startedAt.toISOString(),
      duration_ms: durationMs,
      fingerprint: fingerprint(input),
    });
  } catch {
    console.warn(`agentreplay: failed to record span (${name})`);
  }
}

function patchCreate(resource: object, name: string): boolean {
  const target = resource as Record<string, unknown>;
  const original = target.create;
  if (typeof original !== "function") {
    return false;
  }

  const patched = patchedMethods.get(resource) ?? new Set<string>();
  if (patched.has("create")) {
    return true;
  }

  target.create = function (this: unknown, ...args: unknown[]): unknown {
    const recorder = state;
    if (!recorder?.enabled) {
      return Reflect.apply(original, this, args);
    }

    const startedAt = new Date();
    const started = performance.now();
    let input: JsonRecord;
    try {
      input = requestPayload(args[0]);
    } catch (error) {
      console.warn(`agentreplay: failed to serialize request (${name})`, error);
      input = {};
    }

    let result: unknown;
    try {
      result = Reflect.apply(original, this, args);
    } catch (error) {
      recordSpan(
        recorder,
        name,
        input,
        null,
        errorPayload(error),
        startedAt,
        Math.max(0, performance.now() - started),
      );
      throw error;
    }

    const durationMs = () => Math.max(0, performance.now() - started);
    if (
      typeof result !== "object" ||
      result === null ||
      !("then" in result) ||
      typeof result.then !== "function"
    ) {
      recordSpan(
        recorder,
        name,
        input,
        responsePayload(input.stream === true ? undefined : result, input.stream === true),
        null,
        startedAt,
        durationMs(),
      );
      return result;
    }

    return Promise.resolve(result).then(
      (response) => {
        recordSpan(
          recorder,
          name,
          input,
          responsePayload(response, input.stream === true),
          null,
          startedAt,
          durationMs(),
        );
        return response;
      },
      (error: unknown) => {
        recordSpan(
          recorder,
          name,
          input,
          null,
          errorPayload(error),
          startedAt,
          durationMs(),
        );
        throw error;
      },
    );
  };
  patched.add("create");
  patchedMethods.set(resource, patched);
  return true;
}

function assertPositiveFinite(value: number, label: string): void {
  if (!Number.isFinite(value) || value <= 0) {
    throw new RangeError(`${label} must be a finite positive number`);
  }
}

function ingestUrl(endpoint: string): string {
  const base = endpoint.replace(/\/+$/, "");
  const url = new URL(`${base}${SPANS_PATH}`);
  if (url.protocol !== "http:" && url.protocol !== "https:") {
    throw new TypeError("endpoint must use HTTP or HTTPS");
  }
  return url.toString();
}

export async function init(options: InitOptions = {}): Promise<string> {
  const enabled = options.enabled ?? true;
  const apiKey = options.apiKey ?? env.AGENTREPLAY_API_KEY;
  if (enabled && !apiKey) {
    throw new Error("init() requires apiKey or AGENTREPLAY_API_KEY");
  }

  const flushIntervalMs = options.flushIntervalMs ?? DEFAULT_FLUSH_INTERVAL_MS;
  const maxBatchSize = options.maxBatchSize ?? DEFAULT_MAX_BATCH_SIZE;
  assertPositiveFinite(flushIntervalMs, "flushIntervalMs");
  if (!Number.isInteger(maxBatchSize) || maxBatchSize < 1) {
    throw new RangeError("maxBatchSize must be a positive integer");
  }

  const endpoint = ingestUrl(options.endpoint ?? env.AGENTREPLAY_ENDPOINT ?? DEFAULT_ENDPOINT);
  const fetcher = options.fetch ?? globalThis.fetch;
  if (enabled && typeof fetcher !== "function") {
    throw new Error("global fetch is unavailable; provide fetch in init() options");
  }

  if (state) {
    await shutdown();
  }

  const recorder: RecorderState = {
    apiKey,
    projectId: options.projectId ?? env.AGENTREPLAY_PROJECT_ID,
    endpoint,
    enabled,
    agentVersion: options.agentVersion ?? env.AGENTREPLAY_AGENT_VERSION ?? null,
    framework: options.framework ?? env.AGENTREPLAY_FRAMEWORK ?? null,
    maxBatchSize,
    redact: options.redact,
    fetch: fetcher,
    runId: randomUUID(),
    spans: [],
  };
  state = recorder;

  if (enabled) {
    recorder.timer = setInterval(() => {
      void flush().catch((error: unknown) => {
        console.warn("agentreplay: background export failed", error);
      });
    }, flushIntervalMs);
    recorder.timer.unref?.();
  }

  return recorder.runId;
}

export function instrumentAnthropic<Client extends AnthropicClientLike>(client: Client): Client {
  if (!patchCreate(client.messages, "anthropic.messages.create")) {
    throw new TypeError("Anthropic client must expose messages.create()");
  }
  return client;
}

export function instrumentOpenAI<Client extends OpenAIClientLike>(client: Client): Client {
  const resources: Array<[object | undefined, string]> = [
    [client.chat?.completions, "openai.chat.completions.create"],
    [client.responses, "openai.responses.create"],
  ];
  let patched = false;
  for (const [resource, name] of resources) {
    if (resource && patchCreate(resource, name)) {
      patched = true;
    }
  }
  if (!patched) {
    throw new TypeError("OpenAI client must expose chat.completions.create() or responses.create()");
  }
  return client;
}

export function getRunId(): string | undefined {
  return state?.runId;
}

export function getRecordedSpans(): Span[] {
  return state ? [...state.spans] : [];
}

export async function flush(): Promise<void> {
  const recorder = state;
  if (!recorder?.enabled) {
    return;
  }
  if (recorder.flushPromise) {
    return recorder.flushPromise;
  }

  const pending = (async () => {
    while (recorder.spans.length > 0) {
      const batch = recorder.spans.slice(0, recorder.maxBatchSize);
      const body: JsonRecord = {
        agent_version: recorder.agentVersion,
        framework: recorder.framework,
        spans: batch,
      };
      if (recorder.projectId) {
        body.project_id = recorder.projectId;
      }

      const response = await recorder.fetch(recorder.endpoint, {
        method: "POST",
        headers: {
          Authorization: `Bearer ${recorder.apiKey}`,
          "Content-Type": "application/json",
        },
        signal: AbortSignal.timeout(DEFAULT_REQUEST_TIMEOUT_MS),
        body: JSON.stringify(body),
      });
      if (!response.ok) {
        const detail = (await response.text()).slice(0, 200);
        throw new Error(`ingest returned ${response.status}: ${detail}`);
      }
      recorder.spans.splice(0, batch.length);
    }
  })();
  recorder.flushPromise = pending;
  try {
    await pending;
  } finally {
    if (recorder.flushPromise === pending) {
      recorder.flushPromise = undefined;
    }
  }
}

export async function shutdown(): Promise<void> {
  const recorder = state;
  if (!recorder) {
    return;
  }
  if (recorder.timer) {
    clearInterval(recorder.timer);
    recorder.timer = undefined;
  }
  await flush();
  if (state === recorder) {
    state = undefined;
  }
}
