import type { TrustOut } from "@/lib/control-plane";

type TrustPointInput = Pick<TrustOut, "score" | "band" | "computed_at">;

export interface TrustChartPoint {
  ratio: number;      
  score: number;
  band: string;
  timestamp: string | null;
}

export interface TrustChartTick {
  ratio: number;
  timestamp: string;
}

export function buildTrustChart(history: TrustPointInput[]) {
  const chronological = [...history].reverse();
  const ticks: TrustChartTick[] = [];
  let timeScaled = false;

  if (chronological.length === 0) {
    return { points: [], ticks, timeScaled };
  }

  const times = chronological.map((p) =>
    p.computed_at ? Date.parse(p.computed_at) : Number.NaN
  );
  const allValid = times.every((t) => Number.isFinite(t));
  const distinctTimes = new Set(times.filter((t) => Number.isFinite(t))).size;

  timeScaled = chronological.length > 1 && allValid && distinctTimes > 1;

  const min = timeScaled ? Math.min(...times) : 0;
  const max = timeScaled ? Math.max(...times) : 0;

  const points: TrustChartPoint[] = chronological.map((p, i) => {
    let ratio: number;

    if (chronological.length === 1) {
      ratio = 0.5;
    } else if (timeScaled) {
      ratio = (times[i] - min) / (max - min);
    } else {
      ratio = i / (chronological.length - 1);
    }

    return {
      ratio,
      score: p.score,
      band: p.band,
      timestamp: p.computed_at ?? null,
    };
  });

  if (timeScaled) {
    for (const i of trustLabelIndices(points, 0.3)) {
      const point = points[i];
      if (point?.timestamp) {
        ticks.push({ ratio: point.ratio, timestamp: point.timestamp });
      }
    }
  } else if (chronological.length === 1 && points[0]?.timestamp) {
    ticks.push({ ratio: 0.5, timestamp: points[0].timestamp });
  }

  return { points, ticks, timeScaled };
}

export function trustLabelIndices(points: TrustChartPoint[], minGap = 0.12): number[] {
  if (points.length === 0) return [];
  if (points.length === 1) return [0];

  const selected = [0];

  for (let i = 1; i < points.length - 1; i++) {
    const previous = selected[selected.length - 1];
    if (points[i].ratio - points[previous].ratio >= minGap) {
      selected.push(i);
    }
  }

  const lastIndex = points.length - 1;
  const previous = selected[selected.length - 1];

  if (lastIndex !== previous) {
    const gap = points[lastIndex].ratio - points[previous].ratio;
    if (gap < minGap && selected.length > 1) {
      selected[selected.length - 1] = lastIndex;
    } else {
      selected.push(lastIndex);
    }
  }

  return selected;
}