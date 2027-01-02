import type { ModelRunOut } from "./control-plane";

const NON_RESPONSE_FIELDS = new Set([
  "model",
  "provider",
  "trial",
  "task_class",
  "verdict",
  "error",
  "raw",
  "usage",
  "attempts",
  "cost_usd",
]);

export interface WordSegment {
  text: string;
  kind: "same" | "removed" | "added";
}

export interface StructuralChange {
  path: string;
  before: unknown;
  after: unknown;
}

export function modelRunResponse(run: ModelRunOut): unknown {
  if (run.output === null || run.output === undefined) return null;
  if (typeof run.output !== "object" || Array.isArray(run.output)) return run.output;

  return Object.fromEntries(
    Object.entries(run.output).filter(([key]) => !NON_RESPONSE_FIELDS.has(key))
  );
}

export function modelRunError(run: ModelRunOut): string | null {
  if (run.output === null || typeof run.output !== "object" || Array.isArray(run.output)) return null;
  const error = (run.output as Record<string, unknown>).error;
  return typeof error === "string" && error.length > 0 ? error : null;
}

function stableStringify(value: unknown): string {
  if (Array.isArray(value)) return `[${value.map(stableStringify).join(",")}]`;
  if (value && typeof value === "object") {
    const entries = Object.entries(value as Record<string, unknown>)
      .sort(([left], [right]) => left.localeCompare(right))
      .map(([key, item]) => `${JSON.stringify(key)}:${stableStringify(item)}`);
    return `{${entries.join(",")}}`;
  }
  return JSON.stringify(value);
}

export function findMajorityOutput(
  runs: readonly ModelRunOut[]
): { value: unknown; votes: number; total: number } | null {
  const candidates = runs.flatMap((run) => {
    if (run.verdict === "error" || modelRunError(run) !== null) return [];
    const value = modelRunResponse(run);
    if (value === null) return [];
    const vote = value && typeof value === "object" && !Array.isArray(value) &&
      Object.hasOwn(value, "flight")
      ? { flight: (value as Record<string, unknown>).flight }
      : value;
    return [{ key: stableStringify(vote), value }];
  });

  if (candidates.length === 0) return null;

  const counts = new Map<string, { value: unknown; count: number }>();
  for (const candidate of candidates) {
    const current = counts.get(candidate.key);
    if (current) current.count += 1;
    else counts.set(candidate.key, { value: candidate.value, count: 1 });
  }

  const ranked = [...counts.values()].sort((left, right) => right.count - left.count);
  if (ranked.length > 1 && ranked[0].count === ranked[1].count) return null;
  if (ranked[0].count <= candidates.length / 2) return null;

  return { value: ranked[0].value, votes: ranked[0].count, total: candidates.length };
}

function appendSegment(segments: WordSegment[], segment: WordSegment) {
  if (!segment.text) return;
  const previous = segments.at(-1);
  if (previous?.kind === segment.kind) previous.text += segment.text;
  else segments.push(segment);
}

export function diffWords(before: string, after: string): WordSegment[] {
  if (before === after) return [{ text: before, kind: "same" }];

  const left = before.match(/\s+|[^\s]+/g) ?? [];
  const right = after.match(/\s+|[^\s]+/g) ?? [];
  if (left.length > 250 || right.length > 250) {
    return [
      { text: before, kind: "removed" },
      { text: after, kind: "added" },
    ];
  }

  const lcs = Array.from({ length: left.length + 1 }, () => new Uint16Array(right.length + 1));
  for (let i = left.length - 1; i >= 0; i--) {
    for (let j = right.length - 1; j >= 0; j--) {
      lcs[i][j] = left[i] === right[j]
        ? lcs[i + 1][j + 1] + 1
        : Math.max(lcs[i + 1][j], lcs[i][j + 1]);
    }
  }

  const segments: WordSegment[] = [];
  let i = 0;
  let j = 0;
  while (i < left.length && j < right.length) {
    if (left[i] === right[j]) {
      appendSegment(segments, { text: left[i], kind: "same" });
      i++;
      j++;
    } else if (lcs[i + 1][j] >= lcs[i][j + 1]) {
      appendSegment(segments, { text: left[i], kind: "removed" });
      i++;
    } else {
      appendSegment(segments, { text: right[j], kind: "added" });
      j++;
    }
  }
  while (i < left.length) appendSegment(segments, { text: left[i++], kind: "removed" });
  while (j < right.length) appendSegment(segments, { text: right[j++], kind: "added" });
  return segments;
}

export function structuralDiff(
  before: unknown,
  after: unknown,
  maxChanges = 40
): { changes: StructuralChange[]; truncated: boolean } {
  const changes: StructuralChange[] = [];
  let truncated = false;

  const addChange = (path: string, left: unknown, right: unknown) => {
    if (changes.length === maxChanges) {
      truncated = true;
      return;
    }
    changes.push({ path, before: left, after: right });
  };

  const visit = (left: unknown, right: unknown, path: string, depth: number) => {
    if (truncated) return;
    if (Object.is(left, right)) return;
    if (depth >= 24) {
      addChange(path, left, right);
      return;
    }

    if (Array.isArray(left) && Array.isArray(right)) {
      for (let index = 0; index < Math.max(left.length, right.length); index++) {
        visit(left[index], right[index], `${path}[${index}]`, depth + 1);
      }
      return;
    }

    const leftObject = left !== null && typeof left === "object" && !Array.isArray(left);
    const rightObject = right !== null && typeof right === "object" && !Array.isArray(right);
    if (leftObject && rightObject) {
      const leftRecord = left as Record<string, unknown>;
      const rightRecord = right as Record<string, unknown>;
      const keys = new Set([...Object.keys(leftRecord), ...Object.keys(rightRecord)]);
      for (const key of keys) {
        const keyPath = /^[A-Za-z_$][\w$]*$/.test(key) ? `${path}.${key}` : `${path}[${JSON.stringify(key)}]`;
        visit(leftRecord[key], rightRecord[key], keyPath, depth + 1);
      }
      return;
    }

    addChange(path, left, right);
  };

  visit(before, after, "$", 0);
  return { changes, truncated };
}
