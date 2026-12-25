import type { SpanOut } from "./api";
import { buildSpanTree, type SpanNode } from "./span-tree.ts";

export type DiffKind = "unchanged" | "changed" | "added" | "removed";

export interface ValueDiff {
  path: string;
  kind: "added" | "removed" | "changed";
  left?: unknown;
  right?: unknown;
}

export interface ValueDiffResult {
  diffs: ValueDiff[];
  truncated: boolean;
}

export interface CompareSpanRow {
  key: string;
  kind: DiffKind;
  depth: number;
  left: SpanOut | null;
  right: SpanOut | null;
  reordered: boolean;
  leftIndex: number | null;
  rightIndex: number | null;
  inputChanged: boolean;
  outputChanged: boolean;
  errorChanged: boolean;
  inputDiffs: ValueDiffResult;
  outputDiffs: ValueDiffResult;
  errorDiffs: ValueDiffResult;
  durationDeltaMs: number | null;
}

export interface CompareSummary {
  total: number;
  unchanged: number;
  changed: number;
  added: number;
  removed: number;
  reordered: number;
  outputDiffCount: number;
}

export interface RunComparison {
  rows: CompareSpanRow[];
  summary: CompareSummary;
}

const SEQUENTIAL_BARRIER_TYPES = new Set(["llm", "checkpoint", "alert", "decision"]);
const EMPTY_DIFF: ValueDiffResult = { diffs: [], truncated: false };

function isPlainObject(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

export function deepEqual(a: unknown, b: unknown): boolean {
  if (Object.is(a, b)) return true;
  if (typeof a !== typeof b || a === null || b === null) return false;

  if (Array.isArray(a) || Array.isArray(b)) {
    if (!Array.isArray(a) || !Array.isArray(b) || a.length !== b.length) return false;
    for (let i = 0; i < a.length; i += 1) {
      if (!deepEqual(a[i], b[i])) return false;
    }
    return true;
  }

  if (isPlainObject(a) && isPlainObject(b)) {
    const aKeys = Object.keys(a).filter((k) => a[k] !== undefined);
    const bKeys = Object.keys(b).filter((k) => b[k] !== undefined);
    if (aKeys.length !== bKeys.length) return false;
    for (const key of aKeys) {
      if (!Object.prototype.hasOwnProperty.call(b, key)) return false;
      if (!deepEqual(a[key], b[key])) return false;
    }
    return true;
  }

  return false;
}

function canonicalJson(value: unknown, seen = new WeakSet<object>()): string {
  if (value === null || value === undefined) return "null";
  if (typeof value !== "object") return JSON.stringify(value);
  if (seen.has(value)) return '"[Circular]"';
  seen.add(value);

  if (Array.isArray(value)) {
    return `[${value.map((item) => canonicalJson(item, seen)).join(",")}]`;
  }

  const obj = value as Record<string, unknown>;
  const keys = Object.keys(obj)
    .filter((k) => obj[k] !== undefined)
    .sort();
  return `{${keys.map((k) => `${JSON.stringify(k)}:${canonicalJson(obj[k], seen)}`).join(",")}}`;
}

function joinPath(base: string, key: string): string {
  return /^[A-Za-z_$][A-Za-z0-9_$]*$/.test(key)
    ? `${base}.${key}`
    : `${base}[${JSON.stringify(key)}]`;
}

/**
 * Compute leaf-level structural differences between two JSON-like values.
 * Object key order does not produce diffs; caps output at `maxDiffs` entries.
 */
export function diffValues(
  left: unknown,
  right: unknown,
  maxDiffs = 80,
  maxDepth = 16
): ValueDiffResult {
  if (deepEqual(left, right)) return EMPTY_DIFF;

  const diffs: ValueDiff[] = [];
  let truncated = false;

  const push = (entry: ValueDiff): boolean => {
    if (diffs.length >= maxDiffs) {
      truncated = true;
      return false;
    }
    diffs.push(entry);
    return true;
  };

  const walk = (a: unknown, b: unknown, path: string, depth: number): void => {
    if (truncated || deepEqual(a, b)) return;

    if (depth >= maxDepth) {
      push({ path, kind: "changed", left: a, right: b });
      return;
    }

    if (Array.isArray(a) && Array.isArray(b)) {
      const maxLen = Math.max(a.length, b.length);
      for (let i = 0; i < maxLen; i += 1) {
        if (truncated) return;
        const itemPath = `${path}[${i}]`;
        if (i >= a.length) {
          push({ path: itemPath, kind: "added", right: b[i] });
        } else if (i >= b.length) {
          push({ path: itemPath, kind: "removed", left: a[i] });
        } else if (!deepEqual(a[i], b[i])) {
          walk(a[i], b[i], itemPath, depth + 1);
        }
      }
      return;
    }

    if (isPlainObject(a) && isPlainObject(b)) {
      const keys = Array.from(new Set([...Object.keys(a), ...Object.keys(b)])).sort();
      for (const key of keys) {
        if (truncated) return;
        const hasA = Object.prototype.hasOwnProperty.call(a, key) && a[key] !== undefined;
        const hasB = Object.prototype.hasOwnProperty.call(b, key) && b[key] !== undefined;
        const subPath = joinPath(path, key);
        if (!hasA && hasB) {
          push({ path: subPath, kind: "added", right: b[key] });
        } else if (hasA && !hasB) {
          push({ path: subPath, kind: "removed", left: a[key] });
        } else if (!deepEqual(a[key], b[key])) {
          walk(a[key], b[key], subPath, depth + 1);
        }
      }
      return;
    }

    push({ path, kind: "changed", left: a, right: b });
  };

  walk(left, right, "$", 0);
  return { diffs, truncated };
}

function fingerprintMatchKey(node: SpanNode): string {
  const fp = node.span.fingerprint?.trim();
  if (fp) {
    return `fp:${node.span.type}\0${node.span.name}\0${fp}`;
  }
  return `in:${node.span.type}\0${node.span.name}\0${canonicalJson(node.span.input)}`;
}

function identityMatchKey(node: SpanNode): string {
  return `${node.span.type}\0${node.span.name}`;
}

function countCrossings(i: number, j: number, anchors: Array<[number, number]>): number {
  let count = 0;
  for (const [a, b] of anchors) {
    if ((a < i) !== (b < j)) count += 1;
  }
  return count;
}

/**
 * Align two ordered occurrence index lists `lIndices` and `rIndices` monotonically,
 * picking the matching of size `min(P, Q)` that minimizes anchor crossings and
 * normalized positional drift.
 */
function alignOrderedSubset(
  lIndices: number[],
  rIndices: number[],
  lTotal: number,
  rTotal: number,
  anchors: Array<[number, number]>
): Array<[number, number]> {
  const P = lIndices.length;
  const Q = rIndices.length;
  if (P === 0 || Q === 0) return [];

  const cost = (p: number, q: number): number => {
    const i = lIndices[p];
    const j = rIndices[q];
    const crossings = countCrossings(i, j, anchors);
    const drift = Math.abs(i / Math.max(lTotal, 1) - j / Math.max(rTotal, 1));
    return crossings + drift * 0.001;
  };

  // Match every element of the shorter side while preserving relative order.
  const swapped = P > Q;
  const rows = swapped ? Q : P;
  const cols = swapped ? P : Q;
  const cellCost = (r: number, c: number) => (swapped ? cost(c, r) : cost(r, c));

  const dp: number[][] = Array.from({ length: rows + 1 }, () =>
    new Array<number>(cols + 1).fill(Infinity)
  );
  const take: boolean[][] = Array.from({ length: rows + 1 }, () =>
    new Array<boolean>(cols + 1).fill(false)
  );

  for (let c = 0; c <= cols; c += 1) dp[0][c] = 0;

  for (let r = 1; r <= rows; r += 1) {
    for (let c = r; c <= cols; c += 1) {
      const skip = dp[r][c - 1];
      const match = dp[r - 1][c - 1] + cellCost(r - 1, c - 1);
      if (match <= skip) {
        dp[r][c] = match;
        take[r][c] = true;
      } else {
        dp[r][c] = skip;
      }
    }
  }

  const pairs: Array<[number, number]> = [];
  let r = rows;
  let c = cols;
  while (r > 0 && c > 0) {
    if (take[r][c]) {
      pairs.push(swapped ? [lIndices[c - 1], rIndices[r - 1]] : [lIndices[r - 1], rIndices[c - 1]]);
      r -= 1;
      c -= 1;
    } else {
      c -= 1;
    }
  }
  pairs.reverse();
  return pairs;
}

/**
 * Align unmatched spans sharing `(type, name)` in Pass 2 while never pairing across
 * sequential barrier anchors (`llm`, `checkpoint`, `alert`, `decision`).
 */
function alignWithBarriers(
  lIndices: number[],
  rIndices: number[],
  leftNodes: SpanNode[],
  rightNodes: SpanNode[],
  anchors: Array<[number, number]>
): Array<[number, number]> {
  const P = lIndices.length;
  const Q = rIndices.length;
  if (P === 0 || Q === 0) return [];

  const isAllowed = (i: number, j: number): boolean => {
    const iIsBarrier = SEQUENTIAL_BARRIER_TYPES.has(leftNodes[i].span.type);
    for (const [a, b] of anchors) {
      if ((a < i) !== (b < j)) {
        if (iIsBarrier || SEQUENTIAL_BARRIER_TYPES.has(leftNodes[a].span.type)) {
          return false;
        }
      }
    }
    return true;
  };

  // Maximize matched pairs first; minimize crossing/positional drift as tie-breaker.
  const SCORE_MATCH = 1000;
  const dp: number[][] = Array.from({ length: P + 1 }, () => new Array<number>(Q + 1).fill(0));
  const choice: Array<Array<"left" | "right" | "match">> = Array.from({ length: P + 1 }, () =>
    new Array<"left" | "right" | "match">(Q + 1).fill("left")
  );

  for (let p = 1; p <= P; p += 1) {
    for (let q = 1; q <= Q; q += 1) {
      let best = dp[p - 1][q];
      let bestChoice: "left" | "right" | "match" = "left";

      if (dp[p][q - 1] > best) {
        best = dp[p][q - 1];
        bestChoice = "right";
      }

      const i = lIndices[p - 1];
      const j = rIndices[q - 1];
      if (isAllowed(i, j)) {
        const crossings = countCrossings(i, j, anchors);
        const drift = Math.abs(
          i / Math.max(leftNodes.length, 1) - j / Math.max(rightNodes.length, 1)
        );
        const candidate = dp[p - 1][q - 1] + SCORE_MATCH - crossings - drift * 0.001;
        if (candidate > best) {
          best = candidate;
          bestChoice = "match";
        }
      }

      dp[p][q] = best;
      choice[p][q] = bestChoice;
    }
  }

  const pairs: Array<[number, number]> = [];
  let p = P;
  let q = Q;
  while (p > 0 && q > 0) {
    const c = choice[p][q];
    if (c === "match") {
      pairs.push([lIndices[p - 1], rIndices[q - 1]]);
      p -= 1;
      q -= 1;
    } else if (c === "left") {
      p -= 1;
    } else {
      q -= 1;
    }
  }
  pairs.reverse();
  return pairs;
}

interface SiblingAlignment {
  matchedRightForLeft: (number | null)[];
  matchedLeftForRight: (number | null)[];
  reorderedLeft: boolean[];
}

function alignSiblingLists(leftNodes: SpanNode[], rightNodes: SpanNode[]): SiblingAlignment {
  const L = leftNodes.length;
  const R = rightNodes.length;
  const matchedRightForLeft = new Array<number | null>(L).fill(null);
  const matchedLeftForRight = new Array<number | null>(R).fill(null);
  const anchors: Array<[number, number]> = [];

  const recordPair = (i: number, j: number) => {
    matchedRightForLeft[i] = j;
    matchedLeftForRight[j] = i;
    anchors.push([i, j]);
  };

  // Pass 1: exact fingerprint (or canonical input when fingerprint is null)
  const leftByFp = new Map<string, number[]>();
  const rightByFp = new Map<string, number[]>();
  for (let i = 0; i < L; i += 1) {
    const key = fingerprintMatchKey(leftNodes[i]);
    const list = leftByFp.get(key) ?? [];
    list.push(i);
    leftByFp.set(key, list);
  }
  for (let j = 0; j < R; j += 1) {
    const key = fingerprintMatchKey(rightNodes[j]);
    const list = rightByFp.get(key) ?? [];
    list.push(j);
    rightByFp.set(key, list);
  }

  // Pass 1a: unambiguous 1-to-1 fingerprint matches become anchors first.
  const repeatedFpKeys: string[] = [];
  for (const [key, lList] of leftByFp) {
    const rList = rightByFp.get(key);
    if (!rList || rList.length === 0) continue;
    if (lList.length === 1 && rList.length === 1) {
      recordPair(lList[0], rList[0]);
    } else {
      repeatedFpKeys.push(key);
    }
  }

  // Pass 1b: repeated identical fingerprints pick anchor-consistent occurrences.
  for (const key of repeatedFpKeys) {
    const lList = leftByFp.get(key)!;
    const rList = rightByFp.get(key)!;
    for (const [i, j] of alignOrderedSubset(lList, rList, L, R, anchors)) {
      recordPair(i, j);
    }
  }

  // Pass 2: sequence fallback among remaining unmatched spans with the same (type, name).
  const leftUnmatched = new Map<string, number[]>();
  const rightUnmatched = new Map<string, number[]>();
  for (let i = 0; i < L; i += 1) {
    if (matchedRightForLeft[i] !== null) continue;
    const key = identityMatchKey(leftNodes[i]);
    const list = leftUnmatched.get(key) ?? [];
    list.push(i);
    leftUnmatched.set(key, list);
  }
  for (let j = 0; j < R; j += 1) {
    if (matchedLeftForRight[j] !== null) continue;
    const key = identityMatchKey(rightNodes[j]);
    const list = rightUnmatched.get(key) ?? [];
    list.push(j);
    rightUnmatched.set(key, list);
  }

  const pass1Anchors = [...anchors];
  for (const [key, uL] of leftUnmatched) {
    const uR = rightUnmatched.get(key);
    if (!uR || uR.length === 0) continue;
    for (const [i, j] of alignWithBarriers(uL, uR, leftNodes, rightNodes, pass1Anchors)) {
      recordPair(i, j);
    }
  }

  const reorderedLeft = new Array<boolean>(L).fill(false);
  for (const [i, j] of anchors) {
    if (countCrossings(i, j, anchors) > 0) {
      reorderedLeft[i] = true;
    }
  }

  return { matchedRightForLeft, matchedLeftForRight, reorderedLeft };
}

function buildPairedRow(
  left: SpanOut,
  right: SpanOut,
  depth: number,
  reordered: boolean,
  leftIndex: number,
  rightIndex: number
): CompareSpanRow {
  const inputChanged = !deepEqual(left.input, right.input);
  const outputChanged = !deepEqual(left.output, right.output);
  const errorChanged = !deepEqual(left.error, right.error);
  const kind: DiffKind = inputChanged || outputChanged || errorChanged ? "changed" : "unchanged";

  return {
    key: `${left.id}:${right.id}`,
    kind,
    depth,
    left,
    right,
    reordered,
    leftIndex,
    rightIndex,
    inputChanged,
    outputChanged,
    errorChanged,
    inputDiffs: inputChanged ? diffValues(left.input, right.input) : EMPTY_DIFF,
    outputDiffs: outputChanged ? diffValues(left.output, right.output) : EMPTY_DIFF,
    errorDiffs: errorChanged ? diffValues(left.error, right.error) : EMPTY_DIFF,
    durationDeltaMs: right.duration_ms - left.duration_ms,
  };
}

function buildSingleRow(
  side: "left" | "right",
  span: SpanOut,
  depth: number,
  index: number
): CompareSpanRow {
  const isLeft = side === "left";
  return {
    key: isLeft ? `${span.id}:none` : `none:${span.id}`,
    kind: isLeft ? "removed" : "added",
    depth,
    left: isLeft ? span : null,
    right: isLeft ? null : span,
    reordered: false,
    leftIndex: isLeft ? index : null,
    rightIndex: isLeft ? null : index,
    inputChanged: false,
    outputChanged: false,
    errorChanged: false,
    inputDiffs: EMPTY_DIFF,
    outputDiffs: EMPTY_DIFF,
    errorDiffs: EMPTY_DIFF,
    durationDeltaMs: null,
  };
}

function sortTreeByEpoch(nodes: SpanNode[]): void {
  const byTime = (a: SpanNode, b: SpanNode) => {
    const ta = Date.parse(a.span.started_at);
    const tb = Date.parse(b.span.started_at);
    if (!Number.isNaN(ta) && !Number.isNaN(tb) && ta !== tb) return ta - tb;
    return a.span.started_at < b.span.started_at ? -1 : a.span.started_at > b.span.started_at ? 1 : 0;
  };
  nodes.sort(byTime);
  for (const node of nodes) {
    sortTreeByEpoch(node.children);
  }
}

/**
 * Align and diff two runs' span lists side by side.
 *
 * Builds `parent_id` trees for both runs and aligns each sibling level by
 * `(type, name, fingerprint)` first (so parallel tool calls that finish or start
 * in swapped order still match their exact counterparts), falling back to
 * sequence matching within `(type, name)` for calls whose inputs changed.
 */
export function compareRuns(leftSpans: SpanOut[], rightSpans: SpanOut[]): RunComparison {
  const leftTree = buildSpanTree(leftSpans);
  const rightTree = buildSpanTree(rightSpans);
  sortTreeByEpoch(leftTree);
  sortTreeByEpoch(rightTree);

  const rows: CompareSpanRow[] = [];

  const emitSingleSubtree = (side: "left" | "right", node: SpanNode, index: number) => {
    rows.push(buildSingleRow(side, node.span, node.depth, index));
    node.children.forEach((child, childIdx) => emitSingleSubtree(side, child, childIdx));
  };

  const alignLevel = (leftNodes: SpanNode[], rightNodes: SpanNode[]) => {
    const { matchedRightForLeft, matchedLeftForRight, reorderedLeft } = alignSiblingLists(
      leftNodes,
      rightNodes
    );

    const emitTrailingUnmatchedRight = (afterRightIdx: number) => {
      let k = afterRightIdx + 1;
      while (k < rightNodes.length && matchedLeftForRight[k] === null) {
        emitSingleSubtree("right", rightNodes[k], k);
        k += 1;
      }
    };

    // Any unmatched Right spans before the first matched Right span.
    emitTrailingUnmatchedRight(-1);

    for (let i = 0; i < leftNodes.length; i += 1) {
      const leftNode = leftNodes[i];
      const rIdx = matchedRightForLeft[i];
      if (rIdx === null) {
        emitSingleSubtree("left", leftNode, i);
        continue;
      }

      const rightNode = rightNodes[rIdx];
      rows.push(
        buildPairedRow(
          leftNode.span,
          rightNode.span,
          leftNode.depth,
          reorderedLeft[i],
          i,
          rIdx
        )
      );
      alignLevel(leftNode.children, rightNode.children);
      emitTrailingUnmatchedRight(rIdx);
    }
  };

  alignLevel(leftTree, rightTree);

  const summary: CompareSummary = {
    total: rows.length,
    unchanged: 0,
    changed: 0,
    added: 0,
    removed: 0,
    reordered: 0,
    outputDiffCount: 0,
  };

  for (const row of rows) {
    summary[row.kind] += 1;
    if (row.reordered) summary.reordered += 1;
    if (row.outputChanged) summary.outputDiffCount += 1;
  }

  return { rows, summary };
}

/** Build a canonical, shareable URL path for the side-by-side run compare page. */
export function buildCompareHref(params: {
  left?: string | null;
  right?: string | null;
  onlyDiffs?: boolean;
}): string {
  const q = new URLSearchParams();
  if (params.left) q.set("left", params.left);
  if (params.right) q.set("right", params.right);
  if (params.onlyDiffs) q.set("diff", "1");
  const qs = q.toString();
  return qs ? `/runs/compare?${qs}` : "/runs/compare";
}
