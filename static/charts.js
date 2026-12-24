/**
 * BiliPulse // SIGNAL STUDIO — Dual-Channel Oscilloscope & Broadcast Spectrum Engine
 * Zero external dependencies. Monotone cubic Hermite splines (Fritsch-Carlson),
 * ResizeObserver crisp re-layout, linked crosshair sync, and sharp 0px / 45deg geometry.
 */

import { prefersReducedMotion } from './motion.js?v=20261224c';

/** @type {WeakMap<HTMLElement, object>} */
const containerRegistry = new WeakMap();

/** @type {Map<string, Set<object>>} */
const syncGroups = new Map();

let gradientSeq = 0;

/**
 * Escapes text for safe insertion into SVG/HTML markup.
 * @param {unknown} str
 * @returns {string}
 */
function escapeText(str) {
  return String(str ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

/**
 * Formats coordinate numbers concisely to 2 decimal places.
 * @param {number} n
 * @returns {string}
 */
function f2(n) {
  return Number.isFinite(n) ? Number(n.toFixed(2)).toString() : '0';
}

/**
 * Zero-pads a 2-digit integer.
 * @param {number} n
 * @returns {string}
 */
function pad2(n) {
  return String(Math.floor(Math.abs(n))).padStart(2, '0');
}

/**
 * Parses timestamps in Date, Unix seconds/ms, ISO string, or SQLite datetime formats.
 * @param {string | number | Date | null | undefined} ts
 * @returns {number}
 */
function parseTimestampMs(ts) {
  if (ts instanceof Date) {
    return ts.getTime();
  }
  if (typeof ts === 'number') {
    if (!Number.isFinite(ts)) return Number.NaN;
    return ts >= 1e9 && ts < 1e11 ? ts * 1000 : ts;
  }
  if (typeof ts === 'string') {
    const trimmed = ts.trim();
    if (!trimmed) return Number.NaN;
    if (/^-?\d+(\.\d+)?$/.test(trimmed)) {
      const num = Number(trimmed);
      return num >= 1e9 && num < 1e11 ? num * 1000 : num;
    }
    let parsed = Date.parse(trimmed);
    if (Number.isNaN(parsed) && trimmed.includes(' ')) {
      parsed = Date.parse(trimmed.replace(' ', 'T'));
    }
    return parsed;
  }
  return Number.NaN;
}

/**
 * Formats X-axis time ticks: HH:mm for <=24h span, MM-DD HH:mm for multi-day span.
 * @param {number} tsMs
 * @param {boolean} isMultiDay
 * @param {string} [fallbackLabel]
 * @returns {string}
 */
function formatAxisTime(tsMs, isMultiDay, fallbackLabel = '') {
  if (!Number.isFinite(tsMs) || tsMs < 86400000) {
    return fallbackLabel || '--:--';
  }
  const d = new Date(tsMs);
  if (Number.isNaN(d.getTime())) {
    return fallbackLabel || '--:--';
  }
  const hhmm = `${pad2(d.getHours())}:${pad2(d.getMinutes())}`;
  if (!isMultiDay) return hhmm;
  return `${pad2(d.getMonth() + 1)}-${pad2(d.getDate())} ${hhmm}`;
}

const WEEKDAY_LABELS = ['周日', '周一', '周二', '周三', '周四', '周五', '周六'];

/**
 * Formats full timestamp with weekday prefix for the floating oscilloscope HUD readout.
 * @param {number} tsMs
 * @param {unknown} rawTs
 * @returns {string}
 */
function formatHudTimestamp(tsMs, rawTs) {
  if (Number.isFinite(tsMs) && tsMs >= 86400000) {
    const d = new Date(tsMs);
    if (!Number.isNaN(d.getTime())) {
      const weekday = WEEKDAY_LABELS[d.getDay()];
      return `${weekday} ${pad2(d.getMonth() + 1)}-${pad2(d.getDate())} ${pad2(d.getHours())}:${pad2(d.getMinutes())}:${pad2(d.getSeconds())}`;
    }
  }
  if (rawTs != null && String(rawTs).trim() !== '') {
    return String(rawTs);
  }
  return '--:--:--';
}

/**
 * Normalizes caller point array and guarantees chronological left-to-right order.
 * @param {Array<object>} points
 */
function normalizePoints(points) {
  if (!Array.isArray(points) || points.length === 0) return [];

  let allValidTime = true;
  const mapped = points.map((item, idx) => {
    const rawPoint = item && typeof item === 'object' ? item : { value: item };
    const rawTs =
      rawPoint.ts ?? rawPoint.collected_at_ts ?? rawPoint.collected_at ?? idx;
    const tsMs = parseTimestampMs(rawTs);
    if (!Number.isFinite(tsMs)) {
      allValidTime = false;
    }
    const numVal = Number(rawPoint.value);
    const value = Number.isFinite(numVal) ? numVal : 0;
    return {
      rawPoint,
      ts: rawPoint.ts ?? rawTs,
      tsMs: Number.isFinite(tsMs) ? tsMs : idx * 60000,
      hasValidTime: Number.isFinite(tsMs),
      value,
      raw: rawPoint.raw !== undefined ? String(rawPoint.raw) : undefined,
      hudTime:
        rawPoint.hudTime !== undefined ? String(rawPoint.hudTime) : undefined,
    };
  });

  if (!allValidTime) {
    for (let i = 0; i < mapped.length; i += 1) {
      mapped[i].hasValidTime = false;
    }
  } else if (mapped.length > 1) {
    let needsSort = false;
    for (let i = 1; i < mapped.length; i += 1) {
      if (mapped[i].tsMs < mapped[i - 1].tsMs) {
        needsSort = true;
        break;
      }
    }
    if (needsSort) {
      mapped.sort((a, b) => a.tsMs - b.tsMs);
    }
  }

  mapped.allValidTime = allValidTime;
  return mapped;
}

/**
 * Computes a monotone cubic Hermite spline (Fritsch-Carlson) returning both the
 * SVG path string and exact cubic Bezier segments for O(log k) Y evaluation.
 * Because cp1x = x0 + dx/3 and cp2x = x1 - dx/3, x(t) is strictly linear in t.
 *
 * @param {number[]} xs Strictly increasing X coordinates
 * @param {number[]} ys Corresponding Y coordinates
 * @returns {{ path: string, segments: Array<{x0: number, y0: number, cp1y: number, cp2y: number, x1: number, y1: number}> }}
 */
function buildMonotoneHermiteSpline(xs, ys) {
  const n = xs.length;
  if (n === 0) return { path: '', segments: [] };
  if (n === 1) {
    return { path: `M ${f2(xs[0])} ${f2(ys[0])}`, segments: [] };
  }
  if (n === 2) {
    const dy = ys[1] - ys[0];
    return {
      path: `M ${f2(xs[0])} ${f2(ys[0])} L ${f2(xs[1])} ${f2(ys[1])}`,
      segments: [
        {
          x0: xs[0],
          y0: ys[0],
          cp1y: ys[0] + dy / 3,
          cp2y: ys[1] - dy / 3,
          x1: xs[1],
          y1: ys[1],
        },
      ],
    };
  }

  const dxs = new Array(n - 1);
  const slopes = new Array(n - 1);
  for (let i = 0; i < n - 1; i += 1) {
    const dx = Math.max(1e-4, xs[i + 1] - xs[i]);
    dxs[i] = dx;
    slopes[i] = (ys[i + 1] - ys[i]) / dx;
  }

  const tangents = new Array(n);
  tangents[0] = slopes[0];
  tangents[n - 1] = slopes[n - 2];

  for (let i = 1; i < n - 1; i += 1) {
    const s0 = slopes[i - 1];
    const s1 = slopes[i];
    if (s0 * s1 <= 0) {
      tangents[i] = 0;
    } else {
      const dx0 = dxs[i - 1];
      const dx1 = dxs[i];
      const sum = dx0 + dx1;
      tangents[i] = (3 * sum) / ((sum + dx1) / s0 + (sum + dx0) / s1);
    }
  }

  for (let i = 0; i < n - 1; i += 1) {
    const slope = slopes[i];
    if (Math.abs(slope) < 1e-9) {
      tangents[i] = 0;
      tangents[i + 1] = 0;
    } else {
      const alpha = tangents[i] / slope;
      const beta = tangents[i + 1] / slope;
      const hypot = Math.hypot(alpha, beta);
      if (hypot > 3) {
        const tau = 3 / hypot;
        tangents[i] = tau * alpha * slope;
        tangents[i + 1] = tau * beta * slope;
      }
    }
  }

  const segments = new Array(n - 1);
  let path = `M ${f2(xs[0])} ${f2(ys[0])}`;
  for (let i = 0; i < n - 1; i += 1) {
    const dx = dxs[i];
    const cp1x = xs[i] + dx / 3;
    const cp1y = ys[i] + (tangents[i] * dx) / 3;
    const cp2x = xs[i + 1] - dx / 3;
    const cp2y = ys[i + 1] - (tangents[i + 1] * dx) / 3;
    segments[i] = {
      x0: xs[i],
      y0: ys[i],
      cp1y,
      cp2y,
      x1: xs[i + 1],
      y1: ys[i + 1],
    };
    path += ` C ${f2(cp1x)} ${f2(cp1y)}, ${f2(cp2x)} ${f2(cp2y)}, ${f2(xs[i + 1])} ${f2(ys[i + 1])}`;
  }

  return { path, segments };
}

/**
 * Evaluates exact rendered Y coordinate on a monotone Hermite spline at targetX.
 * @param {Array<{x0: number, y0: number, cp1y: number, cp2y: number, x1: number, y1: number}>} segments
 * @param {number} targetX
 * @param {number} fallbackY
 * @returns {number}
 */
function evalHermiteY(segments, targetX, fallbackY) {
  const m = segments.length;
  if (m === 0) return fallbackY;
  if (targetX <= segments[0].x0) return segments[0].y0;
  if (targetX >= segments[m - 1].x1) return segments[m - 1].y1;

  let lo = 0;
  let hi = m - 1;
  while (lo < hi) {
    const mid = (lo + hi) >> 1;
    if (targetX < segments[mid].x0) {
      hi = mid - 1;
    } else if (targetX > segments[mid].x1) {
      lo = mid + 1;
    } else {
      lo = mid;
      hi = mid;
    }
  }
  const seg = segments[lo];
  const dx = seg.x1 - seg.x0;
  if (dx <= 1e-6) return seg.y0;
  const t = Math.max(0, Math.min(1, (targetX - seg.x0) / dx));
  const u = 1 - t;
  return (
    u * u * u * seg.y0 +
    3 * u * u * t * seg.cp1y +
    3 * u * t * t * seg.cp2y +
    t * t * t * seg.y1
  );
}

/**
 * Estimates SVG spline stroke length mathematically from cubic Bezier segments
 * without triggering an expensive SVG DOM getTotalLength() forced layout flush.
 * @param {Array<{x0: number, y0: number, cp1y: number, cp2y: number, x1: number, y1: number}>} segments
 * @param {number} fallbackLen
 * @returns {number}
 */
function estimateSplineLength(segments, fallbackLen) {
  if (!Array.isArray(segments) || segments.length === 0) {
    return Math.max(0, Number(fallbackLen) || 0);
  }
  const steps = 4;
  let total = 0;
  for (let i = 0; i < segments.length; i += 1) {
    const seg = segments[i];
    const dx = seg.x1 - seg.x0;
    let prevX = seg.x0;
    let prevY = seg.y0;
    for (let s = 1; s <= steps; s += 1) {
      const t = s / steps;
      const u = 1 - t;
      const x = seg.x0 + dx * t;
      const y =
        u * u * u * seg.y0 +
        3 * u * u * t * seg.cp1y +
        3 * u * t * t * seg.cp2y +
        t * t * t * seg.y1;
      total += Math.hypot(x - prevX, y - prevY);
      prevX = x;
      prevY = y;
    }
  }
  // Small margin ensures stroke-dashoffset completely conceals the trace before draw-in
  return Math.ceil(total * 1.03);
}

/**
 * Builds an adaptively smoothed visual series (zero-phase pixel-space local-linear
 * Gaussian filter + knot resampling) while preserving real extrema, monotonicity,
 * sparse/impulse signals, and keeping raw samples untouched for HUD readouts.
 *
 * @param {number[]} xs
 * @param {number[]} rawValues
 * @param {{ rawMin: number, rawMax: number, plotW: number, maxIdx: number, minIdx: number }} meta
 * @returns {{ knotXs: number[], knotVals: number[] }}
 */
function buildVisualSmoothSeries(xs, rawValues, meta) {
  const n = xs.length;
  const { rawMin, rawMax, plotW, maxIdx, minIdx } = meta;
  const span = rawMax - rawMin;

  if (n <= 6 || span <= 0) {
    return { knotXs: xs, knotVals: rawValues };
  }

  const avgStepPx = plotW / Math.max(1, n - 1);
  if (avgStepPx >= 18) {
    return { knotXs: xs, knotVals: rawValues };
  }

  let transitions = 0;
  let isNonDecreasing = true;
  let isNonIncreasing = true;
  for (let i = 1; i < n; i += 1) {
    const diff = rawValues[i] - rawValues[i - 1];
    if (diff !== 0) transitions += 1;
    if (diff < 0) isNonDecreasing = false;
    if (diff > 0) isNonIncreasing = false;
  }

  // Preserve discrete tiny-span impulse / flat-plateau series (e.g., 0..1 viewer blips)
  if (
    (span <= 2 && transitions / (n - 1) < 0.3) ||
    (span <= 4 && transitions <= 10)
  ) {
    return { knotXs: xs, knotVals: rawValues };
  }

  const isMonotonic = isNonDecreasing || isNonIncreasing;
  const densityFactor = Math.max(0, Math.min(1, (18 - avgStepPx) / 14));
  const sigmaPx = isMonotonic
    ? 2.0 + densityFactor * 4.4
    : 2.4 + densityFactor * 5.2;
  const radiusPx = sigmaPx * 3.0;
  const invTwoSigmaSq = 1 / (2 * sigmaPx * sigmaPx);

  // Zero-phase local-linear Gaussian regression in pixel space (sliding window)
  const smoothVals = new Array(n);
  let winStart = 0;
  let winEnd = 0;
  for (let i = 0; i < n; i += 1) {
    const xi = xs[i];
    while (winStart < i && xi - xs[winStart] > radiusPx) {
      winStart += 1;
    }
    if (winEnd < i) winEnd = i;
    while (winEnd + 1 < n && xs[winEnd + 1] - xi <= radiusPx) {
      winEnd += 1;
    }

    let sw = 0;
    let swx = 0;
    let swy = 0;
    let swxx = 0;
    let swxy = 0;
    let winMin = Infinity;
    let winMax = -Infinity;
    const count = winEnd - winStart + 1;

    for (let j = winStart; j <= winEnd; j += 1) {
      const dx = xs[j] - xi;
      const v = rawValues[j];
      const w = Math.exp(-(dx * dx) * invTwoSigmaSq);
      sw += w;
      swx += w * dx;
      swy += w * v;
      swxx += w * dx * dx;
      swxy += w * dx * v;
      if (v < winMin) winMin = v;
      if (v > winMax) winMax = v;
    }

    let est = rawValues[i];
    if (sw > 1e-12) {
      const meanX = swx / sw;
      const meanY = swy / sw;
      const varX = swxx / sw - meanX * meanX;
      if (count >= 3 && varX > 1e-4) {
        const covXY = swxy / sw - meanX * meanY;
        est = meanY - (covXY / varX) * meanX;
      } else {
        est = meanY;
      }
    }

    // Clamp to both local window bounds and global raw bounds (zero overshoot)
    const loBound = Math.max(rawMin, winMin);
    const hiBound = Math.min(rawMax, winMax);
    smoothVals[i] = Math.max(loBound, Math.min(hiBound, est));
  }

  if (isNonDecreasing) {
    smoothVals[0] = rawValues[0];
    smoothVals[n - 1] = rawValues[n - 1];
    for (let i = 1; i < n; i += 1) {
      if (smoothVals[i] < smoothVals[i - 1]) {
        smoothVals[i] = smoothVals[i - 1];
      }
    }
  } else if (isNonIncreasing) {
    smoothVals[0] = rawValues[0];
    smoothVals[n - 1] = rawValues[n - 1];
    for (let i = 1; i < n; i += 1) {
      if (smoothVals[i] > smoothVals[i - 1]) {
        smoothVals[i] = smoothVals[i - 1];
      }
    }
  } else {
    // Smooth C-infinity Gaussian bell anchoring so true peak, trough, and live
    // endpoint align visually with Y-axis ticks & pins without adding sharp spikes
    const bumpSigma = Math.max(4.5, sigmaPx * 0.9);
    const bumpCutoff = bumpSigma * 3.0;
    const invTwoBumpSq = 1 / (2 * bumpSigma * bumpSigma);

    const applySmoothAnchor = (targetIdx, weight) => {
      if (targetIdx < 0 || targetIdx >= n) return;
      const delta = (rawValues[targetIdx] - smoothVals[targetIdx]) * weight;
      if (Math.abs(delta) < 1e-6) return;
      const tx = xs[targetIdx];
      for (let j = targetIdx; j >= 0 && tx - xs[j] <= bumpCutoff; j -= 1) {
        const d = xs[j] - tx;
        smoothVals[j] = Math.max(
          rawMin,
          Math.min(rawMax, smoothVals[j] + delta * Math.exp(-(d * d) * invTwoBumpSq))
        );
      }
      for (let j = targetIdx + 1; j < n && xs[j] - tx <= bumpCutoff; j += 1) {
        const d = xs[j] - tx;
        smoothVals[j] = Math.max(
          rawMin,
          Math.min(rawMax, smoothVals[j] + delta * Math.exp(-(d * d) * invTwoBumpSq))
        );
      }
    };

    const extremaGap = Math.abs(xs[maxIdx] - xs[minIdx]);
    if (extremaGap > bumpSigma * 2.2) {
      applySmoothAnchor(maxIdx, 0.92);
      applySmoothAnchor(minIdx, 0.92);
    } else if (extremaGap > bumpSigma * 1.1) {
      applySmoothAnchor(maxIdx, 0.65);
      applySmoothAnchor(minIdx, 0.65);
    }

    const lastIdx = n - 1;
    if (
      lastIdx !== maxIdx &&
      lastIdx !== minIdx &&
      Math.abs(xs[lastIdx] - xs[maxIdx]) > bumpSigma * 1.4 &&
      Math.abs(xs[lastIdx] - xs[minIdx]) > bumpSigma * 1.4
    ) {
      applySmoothAnchor(lastIdx, 0.85);
    }
  }

  // Resample to clean visual knots so cubic Bezier segments stay uncluttered
  const minKnotStepPx = Math.max(7.0, Math.min(10.5, sigmaPx * 1.3));
  const required = new Set([0, n - 1, maxIdx, minIdx]);
  for (let i = 1; i < n; i += 1) {
    if (xs[i] - xs[i - 1] > minKnotStepPx * 2.5) {
      required.add(i - 1);
      required.add(i);
    }
  }
  const requiredSorted = Array.from(required).sort((a, b) => a - b);

  const knotXs = [];
  const knotVals = [];
  let reqCursor = 0;
  let lastKnotX = -Infinity;

  for (let i = 0; i < n; i += 1) {
    while (reqCursor < requiredSorted.length && requiredSorted[reqCursor] < i) {
      reqCursor += 1;
    }
    const isReq = required.has(i);
    if (isReq) {
      knotXs.push(xs[i]);
      knotVals.push(smoothVals[i]);
      lastKnotX = xs[i];
      continue;
    }
    if (xs[i] - lastKnotX < minKnotStepPx) {
      continue;
    }
    const nextReqIdx =
      reqCursor < requiredSorted.length ? requiredSorted[reqCursor] : -1;
    if (
      nextReqIdx >= 0 &&
      xs[nextReqIdx] - xs[i] < minKnotStepPx * 0.55
    ) {
      continue;
    }
    knotXs.push(xs[i]);
    knotVals.push(smoothVals[i]);
    lastKnotX = xs[i];
  }

  if (knotXs.length < 3) {
    return { knotXs: xs, knotVals: smoothVals };
  }

  return { knotXs, knotVals };
}

/**
 * Estimates rendered pixel width of a compact SVG label string (CJK + tabular digits).
 * @param {string} str
 * @param {number} [fontSize=10]
 * @returns {number}
 */
function estimateSvgTextWidth(str, fontSize = 10) {
  let w = 0;
  for (const ch of String(str ?? '')) {
    if (/[\u4e00-\u9fff\u3000-\u303f\uff00-\uffef]/.test(ch)) {
      w += fontSize * 1.04;
    } else if (/[.,:;!|'·/\s]/.test(ch)) {
      w += fontSize * 0.4;
    } else {
      w += fontSize * 0.64;
    }
  }
  return Math.ceil(w);
}

/**
 * Checks axis-aligned rectangle overlap with optional margin.
 */
function rectsOverlap(a, b, margin = 0) {
  return !(
    a.x1 + margin <= b.x0 ||
    b.x1 + margin <= a.x0 ||
    a.y1 + margin <= b.y0 ||
    b.y1 + margin <= a.y0
  );
}

/**
 * Binary search for nearest coordinate value in a sorted numeric array.
 * @param {number[]} arr
 * @param {number} target
 * @returns {number}
 */
function findNearestInSorted(arr, target) {
  const n = arr.length;
  if (n <= 1) return 0;
  if (target <= arr[0]) return 0;
  if (target >= arr[n - 1]) return n - 1;

  let lo = 0;
  let hi = n - 1;
  while (hi - lo > 1) {
    const mid = (lo + hi) >> 1;
    if (arr[mid] <= target) {
      lo = mid;
    } else {
      hi = mid;
    }
  }
  return Math.abs(arr[lo] - target) <= Math.abs(arr[hi] - target) ? lo : hi;
}

/**
 * Finds matching index in a peer chart by timestamp, falling back to proportional index.
 * @param {Array<{tsMs: number, hasValidTime: boolean}>} peerPoints
 * @param {number} targetTsMs
 * @param {number} sourceRatio
 * @returns {number}
 */
function findPeerSyncIndex(peerPoints, targetTsMs, sourceRatio) {
  const n = peerPoints.length;
  if (n <= 1) return 0;

  const allValidTime =
    peerPoints.allValidTime !== undefined
      ? Boolean(peerPoints.allValidTime)
      : peerPoints.every((p) => p.hasValidTime);

  if (
    Number.isFinite(targetTsMs) &&
    allValidTime &&
    peerPoints[n - 1].tsMs > peerPoints[0].tsMs
  ) {
    let lo = 0;
    let hi = n - 1;
    if (targetTsMs <= peerPoints[0].tsMs) return 0;
    if (targetTsMs >= peerPoints[n - 1].tsMs) return n - 1;
    while (hi - lo > 1) {
      const mid = (lo + hi) >> 1;
      if (peerPoints[mid].tsMs <= targetTsMs) {
        lo = mid;
      } else {
        hi = mid;
      }
    }
    return Math.abs(peerPoints[lo].tsMs - targetTsMs) <=
      Math.abs(peerPoints[hi].tsMs - targetTsMs)
      ? lo
      : hi;
  }

  return Math.max(0, Math.min(n - 1, Math.round(sourceRatio * (n - 1))));
}

/**
 * Tears down an internal chart instance cleanly.
 * @param {object} inst
 */
function disposeInstance(inst) {
  if (!inst || inst.disposed) return;
  inst.disposed = true;

  if (inst.resizeObserver) {
    inst.resizeObserver.disconnect();
    inst.resizeObserver = null;
  }
  if (inst.resizeRaf) {
    cancelAnimationFrame(inst.resizeRaf);
    inst.resizeRaf = 0;
  }
  if (inst.animRaf) {
    cancelAnimationFrame(inst.animRaf);
    inst.animRaf = 0;
  }
  if (inst.animTimer) {
    clearTimeout(inst.animTimer);
    inst.animTimer = 0;
  }
  if (inst.syncGroup && syncGroups.has(inst.syncGroup)) {
    const groupSet = syncGroups.get(inst.syncGroup);
    groupSet.delete(inst);
    if (groupSet.size === 0) {
      syncGroups.delete(inst.syncGroup);
    }
  }
}

/**
 * Disconnects ResizeObservers and removes all chart instances belonging to syncGroup.
 * If syncGroup is omitted/null, clears all registered sync groups cleanly.
 *
 * @param {string | null} [syncGroup]
 */
export function clearChartsInGroup(syncGroup) {
  if (syncGroup == null) {
    for (const groupSet of syncGroups.values()) {
      for (const inst of Array.from(groupSet)) {
        if (inst.container) {
          containerRegistry.delete(inst.container);
        }
        disposeInstance(inst);
      }
    }
    syncGroups.clear();
    return;
  }

  const key = String(syncGroup);
  const groupSet = syncGroups.get(key);
  if (!groupSet) return;

  for (const inst of Array.from(groupSet)) {
    if (inst.container) {
      containerRegistry.delete(inst.container);
    }
    disposeInstance(inst);
  }
  syncGroups.delete(key);
}

/**
 * Renders an interactive Swiss-broadcast oscilloscope SVG telemetry chart inside container.
 *
 * @param {HTMLElement | null} container
 * @param {Array<{ ts: string | number | Date, value: number, raw?: string }>} points
 * @param {object} [options]
 * @param {string} [options.channelColor='var(--sig-cyan)']
 * @param {string} [options.fillId='']
 * @param {string} [options.label='数值']
 * @param {(v: number, point?: { ts: unknown, tsMs: number, value: number, raw?: string }) => string} [options.formatValue]
 * @param {boolean} [options.animate=true]
 * @param {string | null} [options.syncGroup=null]
 * @param {((payload: object | null) => void) | null} [options.onHover=null]
 * @param {string} [options.emptyText='NO SIGNAL // 暂无采样波形']
 */
export function renderTelemetryChart(container, points, options = {}) {
  if (!container) return;

  const {
    channelColor = 'var(--sig-cyan)',
    fillId = '',
    label = '数值',
    formatValue = (v) => Math.round(v).toLocaleString('zh-CN'),
    animate = true,
    animateDuration = 240,
    syncGroup = null,
    onHover = null,
    emptyText = '暂无采样波形',
  } = options;

  const normalized = normalizePoints(points);
  const themeKey =
    typeof document !== 'undefined'
      ? document.documentElement?.dataset?.theme || 'dark'
      : 'dark';
  let h1 = 2166136261 >>> 0;
  let h2 = 0x9e3779b9 >>> 0;
  for (let i = 0; i < normalized.length; i += 1) {
    const p = normalized[i];
    const vInt = Math.round(p.value * 1000) | 0;
    const tLow = Math.trunc(p.tsMs) | 0;
    const tHigh = Math.trunc(p.tsMs / 4294967296) | 0;
    h1 = Math.imul(h1 ^ vInt, 16777619) >>> 0;
    h1 = Math.imul(h1 ^ tLow, 16777619) >>> 0;
    h2 = Math.imul(h2 ^ tHigh, 2246822519) >>> 0;
    h2 = Math.imul(h2 ^ ((vInt + i) | 0), 3266489917) >>> 0;
    if (p.raw !== undefined) {
      for (let c = 0; c < p.raw.length; c += 1) {
        h1 = Math.imul(h1 ^ p.raw.charCodeAt(c), 16777619) >>> 0;
      }
    }
    if (p.hudTime !== undefined) {
      for (let c = 0; c < p.hudTime.length; c += 1) {
        h2 = Math.imul(h2 ^ p.hudTime.charCodeAt(c), 2246822519) >>> 0;
      }
    }
  }
  const syncKey = syncGroup ? String(syncGroup) : '';
  const dataSig = `${themeKey}|${channelColor}|${label}|${syncKey}|${emptyText}|${normalized.length}|${h1.toString(36)}:${h2.toString(36)}`;

  const existing = containerRegistry.get(container);
  if (existing && !existing.disposed && existing.dataSig === dataSig && !animate) {
    // Exact same telemetry series, theme, and channel already rendered — refresh callbacks & skip SVG rebuild
    existing.onHover = typeof onHover === 'function' ? onHover : null;
    existing.formatValue = formatValue;
    return;
  }
  if (existing) {
    disposeInstance(existing);
    containerRegistry.delete(container);
  }
  const resolvedAnimMs = Math.max(60, Math.min(1200, Math.round(Number(animateDuration) || 240)));
  const resolvedAreaDelayMs = Math.min(35, Math.round(resolvedAnimMs * 0.12));

  if (
    typeof window !== 'undefined' &&
    !container.style.position &&
    window.getComputedStyle(container).position === 'static'
  ) {
    container.style.position = 'relative';
  }

  const gradUid = fillId
    ? `${String(fillId).replace(/[^a-zA-Z0-9_-]/g, '')}-${++gradientSeq}`
    : `scope-grad-${++gradientSeq}`;

  const instance = {
    container,
    points: normalized,
    dataSig,
    channelColor,
    gradUid,
    label,
    formatValue,
    syncGroup: syncGroup ? String(syncGroup) : null,
    onHover: typeof onHover === 'function' ? onHover : null,
    emptyText,
    width: 0,
    height: 0,
    xs: [],
    ys: [],
    rawMin: 0,
    rawMax: 0,
    plotX0: 0,
    plotX1: 0,
    plotY0: 0,
    plotY1: 0,
    resizeObserver: null,
    resizeRaf: 0,
    animRaf: 0,
    animTimer: 0,
    disposed: false,
    activateIndex: () => {},
    clearHover: () => {},
  };

  containerRegistry.set(container, instance);
  if (instance.syncGroup) {
    if (!syncGroups.has(instance.syncGroup)) {
      syncGroups.set(instance.syncGroup, new Set());
    }
    syncGroups.get(instance.syncGroup).add(instance);
  }

  /**
   * Builds/rebuilds the SVG + HUD inside container for the current pixel box.
   * @param {boolean} shouldAnimate
   */
  const draw = (shouldAnimate) => {
    if (instance.disposed) return;

    if (instance.animRaf) {
      cancelAnimationFrame(instance.animRaf);
      instance.animRaf = 0;
    }
    if (instance.animTimer) {
      clearTimeout(instance.animTimer);
      instance.animTimer = 0;
    }

    const rect = container.getBoundingClientRect();
    const cs =
      typeof window !== 'undefined'
        ? window.getComputedStyle(container)
        : null;
    const cPadL = cs ? parseFloat(cs.paddingLeft) || 0 : 0;
    const cPadR = cs ? parseFloat(cs.paddingRight) || 0 : 0;
    const cPadT = cs ? parseFloat(cs.paddingTop) || 0 : 0;
    const cPadB = cs ? parseFloat(cs.paddingBottom) || 0 : 0;
    const rawW =
      (rect.width || container.clientWidth || 560) - cPadL - cPadR;
    const rawH =
      (rect.height || container.clientHeight || 236) - cPadT - cPadB;
    const width = Math.max(220, Math.round(rawW));
    const height = Math.max(150, Math.round(rawH));
    const boxW = Math.round(width + cPadL + cPadR);
    const boxH = Math.round(height + cPadT + cPadB);
    instance.width = width;
    instance.height = height;

    // Standby empty state: precision oscilloscope graticule + chamfered status plaque
    if (normalized.length === 0) {
      const pL = 18;
      const pR = 18;
      const pT = 18;
      const pB = 22;
      const gX0 = pL;
      const gX1 = width - pR;
      const gY0 = pT;
      const gY1 = height - pB;
      const gW = Math.max(40, gX1 - gX0);
      const gH = Math.max(40, gY1 - gY0);
      const midY = gY0 + gH / 2;
      const midX = gX0 + gW / 2;

      let gridLines = '';
      for (let i = 0; i <= 4; i += 1) {
        const gy = gY0 + (gH * i) / 4;
        gridLines += `<line class="scope-grid-line" x1="${f2(gX0)}" y1="${f2(gy)}" x2="${f2(gX1)}" y2="${f2(gy)}" stroke="var(--line-grid)" stroke-width="1" />`;
      }
      for (let i = 0; i <= 6; i += 1) {
        const gx = gX0 + (gW * i) / 6;
        gridLines += `<line class="scope-grid-line" x1="${f2(gx)}" y1="${f2(gY0)}" x2="${f2(gx)}" y2="${f2(gY1)}" stroke="var(--line-grid)" stroke-width="1" opacity="0.7" />`;
      }

      const boxW = Math.min(gW - 24, Math.max(200, emptyText.length * 11 + 36));
      const boxH = 34;
      const bx0 = midX - boxW / 2;
      const by0 = midY - boxH / 2;
      const bx1 = midX + boxW / 2;
      const by1 = midY + boxH / 2;
      const c = 7;
      const chamferPts = `${f2(bx0)},${f2(by0)} ${f2(bx1 - c)},${f2(by0)} ${f2(bx1)},${f2(by0 + c)} ${f2(bx1)},${f2(by1)} ${f2(bx0 + c)},${f2(by1)} ${f2(bx0)},${f2(by1 - c)}`;

      container.innerHTML = `
        <svg class="scope-svg scope-svg-empty" viewBox="0 0 ${width} ${height}" width="100%" height="100%" role="img" aria-label="${escapeText(emptyText)}">
          ${gridLines}
          <line x1="${f2(gX0)}" y1="${f2(midY)}" x2="${f2(gX1)}" y2="${f2(midY)}" stroke="${escapeText(channelColor)}" stroke-width="1" stroke-dasharray="6 4" opacity="0.45" />
          <polygon points="${chamferPts}" fill="var(--bg-elevated)" stroke="var(--line-strong)" stroke-width="1" />
          <text x="${f2(midX)}" y="${f2(midY + 4)}" text-anchor="middle" fill="var(--text-muted)" font-family="var(--font-sans, sans-serif)" font-size="11" letter-spacing="0.08em">${escapeText(emptyText)}</text>
        </svg>
      `;
      instance.activateIndex = () => {};
      instance.clearHover = () => {
        if (instance.onHover) instance.onHover(null);
      };
      return;
    }

    // Compute value bounds & 4 tabular Y-axis ticks
    let rawMin = Infinity;
    let rawMax = -Infinity;
    for (let i = 0; i < normalized.length; i += 1) {
      const v = normalized[i].value;
      if (v < rawMin) rawMin = v;
      if (v > rawMax) rawMax = v;
    }
    instance.rawMin = rawMin;
    instance.rawMax = rawMax;

    let yMin = rawMin;
    let yMax = rawMax;
    if (rawMax === rawMin) {
      const pad =
        rawMin === 0 ? 9 : Math.max(3, Math.ceil(Math.abs(rawMin) * 0.02));
      yMin = rawMin >= 0 ? Math.max(0, rawMin - pad) : rawMin - pad;
      yMax = rawMax + pad;
      if (yMax <= yMin) yMax = yMin + 9;
    } else {
      const span = rawMax - rawMin;
      const pad = span * 0.12;
      yMin =
        rawMin >= 0 && rawMin - pad < 0
          ? 0
          : rawMin - pad;
      yMax = rawMax + pad;
    }
    if (yMax - yMin < 3) {
      yMin = rawMin >= 0 ? Math.max(0, Math.floor(yMin)) : Math.floor(yMin);
      yMax = Math.max(Math.ceil(yMax), yMin + 3);
    }

    const yTicks = [];
    let maxTickLen = 4;
    for (let i = 0; i < 4; i += 1) {
      const ratio = i / 3;
      const val = yMin + (yMax - yMin) * ratio;
      const text = formatValue(val);
      if (text.length > maxTickLen) maxTickLen = text.length;
      yTicks.push({ ratio, val, text });
    }

    const padLeft = Math.min(
      88,
      Math.max(48, Math.round(maxTickLen * 6.8 + 14))
    );
    const padRight = 22;
    const padTop = 28;
    const padBottom = 28;

    const plotX0 = padLeft;
    const plotX1 = Math.max(plotX0 + 48, width - padRight);
    const plotY0 = padTop;
    const plotY1 = Math.max(plotY0 + 48, height - padBottom);
    const plotW = plotX1 - plotX0;
    const plotH = plotY1 - plotY0;

    instance.plotX0 = plotX0;
    instance.plotX1 = plotX1;
    instance.plotY0 = plotY0;
    instance.plotY1 = plotY1;

    const valueToY = (val) => {
      const ratio = (val - yMin) / (yMax - yMin || 1);
      return plotY1 - Math.max(0, Math.min(1, ratio)) * plotH;
    };

    const n = normalized.length;
    const tMin = normalized[0].tsMs;
    const tMax = normalized[n - 1].tsMs;
    const timeSpanMs = Math.max(0, tMax - tMin);
    const useTimeScale = Boolean(normalized.allValidTime) && timeSpanMs > 0;
    const isMultiDay = useTimeScale && timeSpanMs > 24 * 3600 * 1000 + 60 * 1000;

    const xs = new Array(n);
    const ys = new Array(n);
    const rawValues = new Array(n);

    if (n === 1) {
      xs[0] = plotX0 + plotW / 2;
      rawValues[0] = normalized[0].value;
      ys[0] = valueToY(rawValues[0]);
    } else {
      for (let i = 0; i < n; i += 1) {
        const rawX = useTimeScale
          ? plotX0 + ((normalized[i].tsMs - tMin) / timeSpanMs) * plotW
          : plotX0 + (i / (n - 1)) * plotW;
        // Enforce strict monotonic X (+0.02px epsilon) so vertical segments never divide by 0
        xs[i] = i > 0 ? Math.max(rawX, xs[i - 1] + 0.02) : rawX;
        rawValues[i] = normalized[i].value;
        ys[i] = valueToY(rawValues[i]);
      }
      // Re-clamp right edge if epsilon nudged past plotX1
      if (xs[n - 1] > plotX1) {
        const scale = plotW / (xs[n - 1] - xs[0] || 1);
        const xStart = xs[0];
        for (let i = 0; i < n; i += 1) {
          xs[i] = plotX0 + (xs[i] - xStart) * scale;
        }
      }
    }

    let maxIdx = 0;
    let minIdx = 0;
    for (let i = 0; i < n; i += 1) {
      if (rawValues[i] >= rawValues[maxIdx]) maxIdx = i;
      if (rawValues[i] < rawValues[minIdx]) minIdx = i;
    }

    // Build adaptively smoothed visual spline while keeping raw samples intact for HUD
    const areaBaseY = yMin < 0 && yMax > 0 ? valueToY(0) : plotY1;
    let curvePath = '';
    let areaPath = '';
    let curveSegments = [];
    const displayYs = new Array(n);

    if (n === 1) {
      const refY = ys[0];
      displayYs[0] = refY;
      curvePath = `M ${f2(plotX0)} ${f2(refY)} L ${f2(plotX1)} ${f2(refY)}`;
      areaPath = `${curvePath} L ${f2(plotX1)} ${f2(areaBaseY)} L ${f2(plotX0)} ${f2(areaBaseY)} Z`;
    } else if (n === 2) {
      displayYs[0] = ys[0];
      displayYs[1] = ys[1];
      const spline = buildMonotoneHermiteSpline(xs, ys);
      curvePath = spline.path;
      curveSegments = spline.segments;
      areaPath = `${curvePath} L ${f2(xs[1])} ${f2(areaBaseY)} L ${f2(xs[0])} ${f2(areaBaseY)} Z`;
    } else {
      const { knotXs, knotVals } = buildVisualSmoothSeries(xs, rawValues, {
        rawMin,
        rawMax,
        plotW,
        maxIdx,
        minIdx,
      });
      const knotYs = knotVals.map(valueToY);
      const spline = buildMonotoneHermiteSpline(knotXs, knotYs);
      curvePath = spline.path;
      curveSegments = spline.segments;
      areaPath = `${curvePath} L ${f2(knotXs[knotXs.length - 1])} ${f2(areaBaseY)} L ${f2(knotXs[0])} ${f2(areaBaseY)} Z`;
      for (let i = 0; i < n; i += 1) {
        displayYs[i] = evalHermiteY(curveSegments, xs[i], ys[i]);
      }
    }

    instance.xs = xs;
    instance.ys = displayYs;

    // Build technical millimeter grid + Y/X tick labels
    let gridSvg = '';
    let axisLabelsSvg = '';

    // Minor horizontal graticules (sub-divisions between the 4 major Y ticks)
    for (let i = 0; i < 3; i += 1) {
      const subRatio = (i + 0.5) / 3;
      const subY = plotY1 - subRatio * plotH;
      gridSvg += `<line class="scope-grid-line" x1="${f2(plotX0)}" y1="${f2(subY)}" x2="${f2(plotX1)}" y2="${f2(subY)}" stroke="var(--line-grid)" stroke-width="1" stroke-dasharray="2 6" opacity="0.45" />`;
    }

    // 4 major horizontal grid lines & tabular Y-axis labels
    for (let i = 0; i < yTicks.length; i += 1) {
      const tk = yTicks[i];
      const gy = plotY1 - tk.ratio * plotH;
      gridSvg += `<line class="scope-grid-line" x1="${f2(plotX0)}" y1="${f2(gy)}" x2="${f2(plotX1)}" y2="${f2(gy)}" stroke="var(--line-grid)" stroke-width="1" />`;
      gridSvg += `<line x1="${f2(plotX0 - 4)}" y1="${f2(gy)}" x2="${f2(plotX0)}" y2="${f2(gy)}" stroke="var(--line-strong)" stroke-width="1" />`;
      axisLabelsSvg += `<text x="${f2(plotX0 - 7)}" y="${f2(gy + 3.5)}" text-anchor="end" fill="var(--text-muted)" font-family="var(--font-sans, sans-serif)" font-size="10" style="font-variant-numeric: tabular-nums;">${escapeText(tk.text)}</text>`;
    }

    // X-axis vertical grid lines & time tick labels
    if (n === 1) {
      const cx = xs[0];
      const tLabel = formatAxisTime(
        normalized[0].tsMs,
        false,
        String(normalized[0].ts ?? '')
      );
      gridSvg += `<line class="scope-grid-line" x1="${f2(cx)}" y1="${f2(plotY0)}" x2="${f2(cx)}" y2="${f2(plotY1)}" stroke="var(--line-grid)" stroke-width="1" />`;
      axisLabelsSvg += `<text x="${f2(cx)}" y="${f2(plotY1 + 17)}" text-anchor="middle" fill="var(--text-muted)" font-family="var(--font-sans, sans-serif)" font-size="10" style="font-variant-numeric: tabular-nums;">${escapeText(tLabel)}</text>`;
    } else {
      const xTickCount = isMultiDay
        ? Math.min(4, Math.max(2, Math.floor(plotW / 135) + 1))
        : Math.min(5, Math.max(3, Math.floor(plotW / 100) + 1));

      for (let i = 0; i < xTickCount; i += 1) {
        const ratio = xTickCount === 1 ? 0.5 : i / (xTickCount - 1);
        const gx = plotX0 + ratio * plotW;
        const sampleIdx = Math.round(ratio * (n - 1));
        const tickTs = useTimeScale
          ? tMin + ratio * timeSpanMs
          : normalized[sampleIdx].tsMs;
        const tLabel = formatAxisTime(
          tickTs,
          isMultiDay,
          `#${sampleIdx + 1}`
        );
        const anchor =
          i === 0 ? 'start' : i === xTickCount - 1 ? 'end' : 'middle';

        gridSvg += `<line class="scope-grid-line" x1="${f2(gx)}" y1="${f2(plotY0)}" x2="${f2(gx)}" y2="${f2(plotY1)}" stroke="var(--line-grid)" stroke-width="1" opacity="0.75" />`;
        gridSvg += `<line x1="${f2(gx)}" y1="${f2(plotY1)}" x2="${f2(gx)}" y2="${f2(plotY1 + 4)}" stroke="var(--line-strong)" stroke-width="1" />`;
        axisLabelsSvg += `<text x="${f2(gx)}" y="${f2(plotY1 + 17)}" text-anchor="${anchor}" fill="var(--text-muted)" font-family="var(--font-sans, sans-serif)" font-size="10" style="font-variant-numeric: tabular-nums;">${escapeText(tLabel)}</text>`;
      }
    }

    // Plot boundary hairlines (left & bottom strong axes, plus 0-reference when spanning negative/positive)
    if (yMin < 0 && yMax > 0) {
      const zeroY = valueToY(0);
      gridSvg += `<line x1="${f2(plotX0)}" y1="${f2(zeroY)}" x2="${f2(plotX1)}" y2="${f2(zeroY)}" stroke="var(--line-strong)" stroke-width="1" stroke-dasharray="4 3" opacity="0.8" />`;
    }
    gridSvg += `<line x1="${f2(plotX0)}" y1="${f2(plotY0)}" x2="${f2(plotX0)}" y2="${f2(plotY1)}" stroke="var(--line-strong)" stroke-width="1" />`;
    gridSvg += `<line x1="${f2(plotX0)}" y1="${f2(plotY1)}" x2="${f2(plotX1)}" y2="${f2(plotY1)}" stroke="var(--line-strong)" stroke-width="1" />`;

    const lastX = xs[n - 1];
    const lastY = displayYs[n - 1];

    // Sample rendered curve densely for exact pin-to-curve collision avoidance
    const denseCurvePts = [];
    if (n >= 2 && curveSegments.length > 0) {
      const sampleCount = Math.max(48, Math.min(240, Math.round(plotW / 3.5)));
      const xStart = xs[0];
      const xSpan = Math.max(1e-4, xs[n - 1] - xStart);
      for (let s = 0; s <= sampleCount; s += 1) {
        const cx = xStart + (s / sampleCount) * xSpan;
        denseCurvePts.push({ x: cx, y: evalHermiteY(curveSegments, cx, plotY1) });
      }
    }

    // Peak (MAX) and Trough (MIN) curve-aware callout pins with crisp backdrop
    let pinsSvg = '';
    if (n >= 2) {
      const showMin = n >= 4 && rawMin < rawMax && minIdx !== maxIdx;
      const placedBoxes = [];
      const beaconBox = {
        x0: lastX - 11,
        y0: lastY - 11,
        x1: lastX + 11,
        y1: lastY + 11,
      };

      const buildPin = (idx, tag, isMax) => {
        const px = xs[idx];
        const py = displayYs[idx];
        const isLiveEnd = idx === n - 1;
        const valStr = `${tag} ${formatValue(rawValues[idx], normalized[idx])}`;
        const textW = estimateSvgTextWidth(valStr, 10);
        const boxPadX = 5;
        const boxW = textW + boxPadX * 2;
        const boxH = 16;
        const stemH = 8;

        const yOffsets = isMax
          ? [-14, -22, -32, -44, 16, 26, 38]
          : [13, 21, -16, -24, -34, -46, -58, -70];
        const dirs = px > plotX0 + plotW * 0.55 ? [-1, 1] : [1, -1];

        const minBoxX = plotX0 + 2;
        const maxBoxX = plotX1 - 2;
        const minBoxY = 4;
        const maxBoxY = plotY1 - 2;

        let best = null;
        for (const dy of yOffsets) {
          const elbowY = py + dy;
          const isPreferredV = isMax ? dy < 0 : dy > 0;
          for (const dir of dirs) {
            const boxX0 = dir > 0 ? px + stemH : px - stemH - boxW;
            const boxX1 = boxX0 + boxW;
            const boxY0 = elbowY - boxH / 2;
            const boxY1 = elbowY + boxH / 2;
            const box = { x0: boxX0, y0: boxY0, x1: boxX1, y1: boxY1 };

            let score = Math.abs(dy) * 1.55;
            if (!isPreferredV) score += 14;
            if (dir !== dirs[0]) score += 4;

            // Strict plot-bounds guard
            if (boxX0 < minBoxX) score += 12000 + (minBoxX - boxX0) * 60;
            if (boxX1 > maxBoxX) score += 12000 + (boxX1 - maxBoxX) * 60;
            if (boxY0 < minBoxY) score += 12000 + (minBoxY - boxY0) * 60;
            if (boxY1 > maxBoxY) score += 12000 + (boxY1 - maxBoxY) * 60;

            // Avoid colliding with the rendered curve
            let curveHits = 0;
            let stemHits = 0;
            const padBox = 4;
            const stemX0 = Math.min(px, px + dir * stemH);
            const stemX1 = Math.max(px, px + dir * stemH);
            for (let k = 0; k < denseCurvePts.length; k += 1) {
              const cp = denseCurvePts[k];
              if (cp.x >= boxX0 - padBox && cp.x <= boxX1 + padBox) {
                if (cp.y >= boxY0 - padBox && cp.y <= boxY1 + padBox) {
                  curveHits += 1;
                }
              }
              if (
                Math.abs(cp.x - px) > 3 &&
                cp.x >= stemX0 &&
                cp.x <= stemX1 &&
                Math.abs(cp.y - elbowY) < 4
              ) {
                stemHits += 1;
              }
            }
            score += curveHits * 460 + stemHits * 90;

            // Avoid colliding with already placed pins
            for (const prevBox of placedBoxes) {
              if (rectsOverlap(box, prevBox, 6)) {
                score += 6500;
              }
            }

            // Avoid colliding with the live endpoint beacon
            if (rectsOverlap(box, beaconBox, 2)) {
              score += 1200;
            }

            if (!best || score < best.score) {
              best = { score, dir, elbowY, box };
            }
          }
        }

        const chosen = best;
        placedBoxes.push(chosen.box);

        const dir = chosen.dir;
        const elbowY = chosen.elbowY;
        const { x0: boxX0, y0: boxY0, x1: boxX1 } = chosen.box;
        const anchor = dir > 0 ? 'start' : 'end';
        const textX = dir > 0 ? boxX0 + boxPadX : boxX1 - boxPadX;
        const textY = elbowY + 3.5;
        const stemEndX = dir > 0 ? boxX0 : boxX1;
        const stemStartY = isLiveEnd
          ? py + (elbowY < py ? -5 : 5)
          : py;

        const pinColor = isMax ? channelColor : 'var(--text-secondary)';
        const diamond = `${f2(px)},${f2(py - 3)} ${f2(px + 3)},${f2(py)} ${f2(px)},${f2(py + 3)} ${f2(px - 3)},${f2(py)}`;
        const markerSvg = isLiveEnd
          ? ''
          : `<polygon points="${diamond}" fill="var(--bg-elevated)" stroke="${escapeText(pinColor)}" stroke-width="1.2" />`;

        return `
          <g class="scope-pin ${isMax ? 'scope-pin-max' : 'scope-pin-min'}">
            <polyline points="${f2(px)},${f2(stemStartY)} ${f2(px)},${f2(elbowY)} ${f2(stemEndX)},${f2(elbowY)}" fill="none" stroke="${escapeText(pinColor)}" stroke-width="1" opacity="0.88" />
            ${markerSvg}
            <rect class="scope-pin-bg" x="${f2(boxX0)}" y="${f2(boxY0)}" width="${f2(boxW)}" height="${f2(boxH)}" fill="var(--bg-void)" fill-opacity="0.88" stroke="${escapeText(pinColor)}" stroke-opacity="0.32" stroke-width="1" />
            <text x="${f2(textX)}" y="${f2(textY)}" text-anchor="${anchor}" fill="${escapeText(pinColor)}" font-family="var(--font-sans, sans-serif)" font-size="10" font-weight="500" style="font-variant-numeric: tabular-nums;">${escapeText(valStr)}</text>
          </g>
        `;
      };

      pinsSvg += buildPin(maxIdx, '最高', true);
      if (showMin) {
        pinsSvg += buildPin(minIdx, '最低', false);
      }
    }

    container.innerHTML = `
      <svg class="scope-svg" viewBox="0 0 ${width} ${height}" width="100%" height="100%" style="display: block; touch-action: pan-y; user-select: none;">
        <defs>
          <linearGradient id="${escapeText(gradUid)}" x1="0" y1="0" x2="0" y2="1">
            <stop offset="0%" stop-color="${escapeText(channelColor)}" stop-opacity="0.32" />
            <stop offset="68%" stop-color="${escapeText(channelColor)}" stop-opacity="0.07" />
            <stop offset="100%" stop-color="${escapeText(channelColor)}" stop-opacity="0" />
          </linearGradient>
        </defs>
        <g class="scope-grid">${gridSvg}</g>
        <path class="scope-area" d="${areaPath}" fill="url(#${escapeText(gradUid)})" />
        <path class="scope-curve" d="${curvePath}" fill="none" stroke="${escapeText(channelColor)}" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" />
        <g class="scope-pins">${pinsSvg}</g>
        <g class="scope-axes">${axisLabelsSvg}</g>
        <g class="scope-live-endpoint">
          <circle class="scope-beacon-ring" cx="${f2(lastX)}" cy="${f2(lastY)}" r="7.5" fill="none" stroke="${escapeText(channelColor)}" stroke-width="1.4" style="transform-box: fill-box; transform-origin: center;" />
          <circle class="scope-beacon" cx="${f2(lastX)}" cy="${f2(lastY)}" r="3.5" fill="${escapeText(channelColor)}" />
        </g>
        <g class="scope-crosshair" style="opacity: 0; pointer-events: none;">
          <line class="scope-crosshair-v" x1="0" y1="${f2(plotY0)}" x2="0" y2="${f2(plotY1)}" stroke="${escapeText(channelColor)}" stroke-width="1" stroke-dasharray="3 3" />
          <line class="scope-crosshair-h" x1="${f2(plotX0)}" y1="0" x2="${f2(plotX1)}" y2="0" stroke="var(--line-strong)" stroke-width="1" stroke-dasharray="2 4" />
          <circle class="scope-crosshair-halo" cx="0" cy="0" r="7" fill="none" stroke="${escapeText(channelColor)}" stroke-width="1.3" opacity="0.85" />
          <circle class="scope-crosshair-dot" cx="0" cy="0" r="3.2" fill="var(--bg-elevated)" stroke="${escapeText(channelColor)}" stroke-width="2" />
        </g>
      </svg>
      <div class="scope-hud" aria-hidden="true" style="position: absolute; top: 0; left: 0; opacity: 0; visibility: hidden; pointer-events: none; z-index: 12; border-radius: 0;">
        <div class="scope-hud-time mono"></div>
        <div class="scope-hud-row">
          <span class="scope-hud-label"></span>
          <strong class="scope-hud-value mono"></strong>
        </div>
      </div>
    `;

    const svgEl = container.querySelector('.scope-svg');
    const curveEl = container.querySelector('.scope-curve');
    const areaEl = container.querySelector('.scope-area');
    const crosshairGroup = container.querySelector('.scope-crosshair');
    const vLine = container.querySelector('.scope-crosshair-v');
    const hLine = container.querySelector('.scope-crosshair-h');
    const haloEl = container.querySelector('.scope-crosshair-halo');
    const dotEl = container.querySelector('.scope-crosshair-dot');
    const hudEl = container.querySelector('.scope-hud');
    const hudTimeEl = container.querySelector('.scope-hud-time');
    const hudLabelEl = container.querySelector('.scope-hud-label');
    const hudValueEl = container.querySelector('.scope-hud-value');

    // Animated oscilloscope trace draw-in (batched via rAF to avoid forced synchronous reflows)
    if (shouldAnimate && !prefersReducedMotion() && curveEl && areaEl) {
      const pathLen = estimateSplineLength(curveSegments, plotX1 - plotX0);

      if (pathLen > 0) {
        curveEl.style.transition = 'none';
        curveEl.style.strokeDasharray = `${pathLen}`;
        curveEl.style.strokeDashoffset = `${pathLen}`;
        areaEl.style.transition = 'none';
        areaEl.style.opacity = '0';

        instance.animRaf = requestAnimationFrame(() => {
          instance.animRaf = 0;
          if (instance.disposed) return;
          instance.animRaf = requestAnimationFrame(() => {
            instance.animRaf = 0;
            if (instance.disposed) return;
            curveEl.style.transition =
              `stroke-dashoffset ${resolvedAnimMs}ms cubic-bezier(0.16, 1, 0.3, 1)`;
            curveEl.style.strokeDashoffset = '0';
            areaEl.style.transition =
              `opacity ${resolvedAnimMs}ms cubic-bezier(0.16, 1, 0.3, 1) ${resolvedAreaDelayMs}ms`;
            areaEl.style.opacity = '1';

            instance.animTimer = setTimeout(() => {
              if (instance.disposed) return;
              curveEl.style.transition = '';
              curveEl.style.strokeDasharray = '';
              curveEl.style.strokeDashoffset = '';
              areaEl.style.transition = '';
              instance.animTimer = 0;
            }, resolvedAnimMs + resolvedAreaDelayMs + 40);
          });
        });
      }
    }

    /**
     * Activates crosshair + chamfered HUD at sample index on this chart instance.
     * @param {number} idx
     */
    instance.activateIndex = (idx) => {
      if (instance.disposed || n === 0) return;
      const safeIdx = Math.max(0, Math.min(n - 1, idx));
      const pt = normalized[safeIdx];
      const px = xs[safeIdx];
      const py = displayYs[safeIdx];
      const deltaFromStart = pt.value - normalized[0].value;

      if (crosshairGroup && vLine && hLine && haloEl && dotEl) {
        vLine.setAttribute('x1', f2(px));
        vLine.setAttribute('x2', f2(px));
        hLine.setAttribute('y1', f2(py));
        hLine.setAttribute('y2', f2(py));
        haloEl.setAttribute('cx', f2(px));
        haloEl.setAttribute('cy', f2(py));
        dotEl.setAttribute('cx', f2(px));
        dotEl.setAttribute('cy', f2(py));
        crosshairGroup.style.opacity = '1';
      }

      if (hudEl && hudTimeEl && hudLabelEl && hudValueEl) {
        const formattedVal = instance.formatValue(pt.value, pt);
        hudTimeEl.textContent =
          pt.hudTime || formatHudTimestamp(pt.tsMs, pt.ts);
        hudLabelEl.textContent = `${label}：`;
        hudValueEl.textContent = formattedVal;

        hudEl.classList.add('is-active');
        hudEl.style.visibility = 'visible';
        hudEl.style.opacity = '1';

        const hudW = hudEl.offsetWidth || 164;
        const hudH = hudEl.offsetHeight || 48;
        const absX = cPadL + px;
        const absY = cPadT + py;
        const placeLeft = absX + 14 + hudW > boxW - 8;
        const rawHudX = placeLeft ? absX - hudW - 14 : absX + 14;
        const rawHudY = absY - hudH * 0.5;
        const clampedX = Math.max(6, Math.min(boxW - hudW - 6, rawHudX));
        const clampedY = Math.max(6, Math.min(boxH - hudH - 6, rawHudY));
        hudEl.style.transform = `translate3d(${Math.round(clampedX)}px, ${Math.round(clampedY)}px, 0)`;
      }

      if (instance.onHover) {
        instance.onHover({
          point: {
            ...pt.rawPoint,
            ts: pt.ts,
            tsMs: pt.tsMs,
            value: pt.value,
            raw: pt.raw,
            formattedTime: formatHudTimestamp(pt.tsMs, pt.ts),
            formattedValue: instance.formatValue(pt.value, pt),
          },
          index: safeIdx,
          deltaFromStart,
          min: rawMin,
          max: rawMax,
        });
      }
    };

    /**
     * Hides crosshair + HUD and notifies caller onHover(null).
     */
    instance.clearHover = () => {
      if (crosshairGroup) {
        crosshairGroup.style.opacity = '0';
      }
      if (hudEl) {
        hudEl.classList.remove('is-active');
        hudEl.style.opacity = '0';
        hudEl.style.visibility = 'hidden';
      }
      if (instance.onHover) {
        instance.onHover(null);
      }
    };

    if (svgEl) {
      const handlePointer = (event) => {
        if (instance.disposed || n === 0) return;
        const box = svgEl.getBoundingClientRect();
        if (box.width <= 0) return;

        const svgX = ((event.clientX - box.left) / box.width) * width;
        const nearestIdx = findNearestInSorted(xs, svgX);
        const activePoint = normalized[nearestIdx];
        const sourceRatio = n > 1 ? nearestIdx / (n - 1) : 0;

        if (instance.syncGroup && syncGroups.has(instance.syncGroup)) {
          const peers = syncGroups.get(instance.syncGroup);
          for (const peer of Array.from(peers)) {
            if (!peer.container || !peer.container.isConnected) {
              disposeInstance(peer);
              continue;
            }
            if (peer === instance) {
              peer.activateIndex(nearestIdx);
            } else if (peer.points.length > 0) {
              const peerIdx = findPeerSyncIndex(
                peer.points,
                activePoint.tsMs,
                sourceRatio
              );
              peer.activateIndex(peerIdx);
            }
          }
        } else {
          instance.activateIndex(nearestIdx);
        }
      };

      const handleLeave = () => {
        if (instance.disposed) return;
        if (instance.syncGroup && syncGroups.has(instance.syncGroup)) {
          const peers = syncGroups.get(instance.syncGroup);
          for (const peer of Array.from(peers)) {
            if (!peer.container || !peer.container.isConnected) {
              disposeInstance(peer);
              continue;
            }
            peer.clearHover();
          }
        } else {
          instance.clearHover();
        }
      };

      svgEl.addEventListener('pointermove', handlePointer);
      svgEl.addEventListener('pointerdown', handlePointer);
      svgEl.addEventListener('pointerleave', handleLeave);
      svgEl.addEventListener('pointercancel', handleLeave);
    }
  };

  draw(Boolean(animate));

  if (typeof ResizeObserver === 'function') {
    const ro = new ResizeObserver(() => {
      if (instance.disposed) return;
      if (!container.isConnected) {
        ro.disconnect();
        return;
      }
      if (instance.resizeRaf) {
        cancelAnimationFrame(instance.resizeRaf);
      }
      instance.resizeRaf = requestAnimationFrame(() => {
        instance.resizeRaf = 0;
        if (instance.disposed) return;
        if (!container.isConnected) {
          ro.disconnect();
          return;
        }
        const nextRect = container.getBoundingClientRect();
        const cs =
          typeof window !== 'undefined'
            ? window.getComputedStyle(container)
            : null;
        const pH = cs
          ? (parseFloat(cs.paddingLeft) || 0) +
            (parseFloat(cs.paddingRight) || 0)
          : 0;
        const pV = cs
          ? (parseFloat(cs.paddingTop) || 0) +
            (parseFloat(cs.paddingBottom) || 0)
          : 0;
        const nextW = Math.round(
          (nextRect.width || container.clientWidth || 0) - pH
        );
        const nextH = Math.round(
          (nextRect.height || container.clientHeight || 0) - pV
        );
        if (nextW <= 0 || nextH <= 0) return;
        if (
          Math.abs(nextW - instance.width) < 1 &&
          Math.abs(nextH - instance.height) < 1
        ) {
          return;
        }
        draw(false);
      });
    });
    ro.observe(container);
    instance.resizeObserver = ro;
  }
}

/**
 * Downsamples or left-pads numeric samples into a crisp broadcast spectrum bar meter
 * with 0px sharp rectangular geometry, staggered entrance, and brightest live newest bar.
 *
 * @param {HTMLElement | null} container
 * @param {number[]} values
 * @param {object} [options]
 * @param {string} [options.color='var(--sig-cyan)']
 * @param {number} [options.bars=24]
 */
export function renderSparkWave(container, values, options = {}) {
  if (!container) return;

  const { color = 'var(--sig-cyan)', bars = 24 } = options;
  const barCount = Math.max(4, Math.min(64, Math.round(Number(bars) || 24)));
  const clean = Array.isArray(values)
    ? values.map((v) => Number(v)).filter((v) => Number.isFinite(v))
    : [];

  /** @type {Array<{ value: number, active: boolean }>} */
  const slots = new Array(barCount);

  if (clean.length === 0) {
    for (let i = 0; i < barCount; i += 1) {
      slots[i] = { value: 0, active: false };
    }
  } else if (clean.length <= barCount) {
    const padCount = barCount - clean.length;
    for (let i = 0; i < padCount; i += 1) {
      slots[i] = { value: 0, active: false };
    }
    for (let i = 0; i < clean.length; i += 1) {
      slots[padCount + i] = { value: clean[i], active: true };
    }
  } else {
    for (let i = 0; i < barCount; i += 1) {
      if (i === barCount - 1) {
        // Always pin newest rightmost bar to exact latest sample
        slots[i] = { value: clean[clean.length - 1], active: true };
      } else {
        const start = Math.floor((i * clean.length) / barCount);
        const end = Math.max(
          start + 1,
          Math.floor(((i + 1) * clean.length) / barCount)
        );
        let sum = 0;
        for (let k = start; k < end; k += 1) {
          sum += clean[k];
        }
        slots[i] = { value: sum / (end - start), active: true };
      }
    }
  }

  let minVal = Infinity;
  let maxVal = -Infinity;
  for (let i = 0; i < barCount; i += 1) {
    if (!slots[i].active) continue;
    if (slots[i].value < minVal) minVal = slots[i].value;
    if (slots[i].value > maxVal) maxVal = slots[i].value;
  }

  const vw = barCount * 6;
  const vh = 44;
  const maxBarH = vh - 4;
  const stepX = 6;
  const barW = 4;

  const computeSlotMetrics = (slot, idx) => {
    if (!slot.active) {
      return {
        ratio: 0.06,
        opacity: 0.18,
        fill: 'var(--line-strong)',
        isNewest: false,
      };
    }

    let ratio;
    if (maxVal > minVal) {
      const norm = (slot.value - minVal) / (maxVal - minVal);
      ratio = 0.18 + norm * 0.82;
    } else {
      ratio = maxVal === 0 ? 0.12 : 0.58;
    }

    const isNewest = idx === barCount - 1;
    const progress = barCount > 1 ? idx / (barCount - 1) : 1;
    const opacity = isNewest ? 1 : Number((0.3 + progress * 0.56).toFixed(2));

    return {
      ratio: Math.max(0.06, Math.min(1, ratio)),
      opacity,
      fill: color,
      isNewest,
    };
  };

  const reduced = prefersReducedMotion();
  const existingSvg = container.querySelector(
    `svg.spark-svg[data-bars="${barCount}"]`
  );

  // Smooth compositor scaleY update in-place on live ticks (zero DOM flicker)
  if (existingSvg) {
    const barEls = existingSvg.querySelectorAll('rect.spark-bar');
    const capEl = existingSvg.querySelector('rect.spark-live-cap');
    if (barEls.length === barCount) {
      for (let i = 0; i < barCount; i += 1) {
        const m = computeSlotMetrics(slots[i], i);
        const rectEl = barEls[i];
        rectEl.setAttribute('fill', m.fill);
        rectEl.setAttribute('fill-opacity', String(m.opacity));
        rectEl.style.transition = reduced
          ? 'none'
          : 'transform 420ms cubic-bezier(0.16, 1, 0.3, 1), fill-opacity 280ms ease';
        rectEl.style.transform = `scaleY(${m.ratio.toFixed(4)})`;

        if (m.isNewest && capEl) {
          const capY = vh - 1 - maxBarH * m.ratio;
          capEl.setAttribute('y', f2(Math.max(1, capY - 1.5)));
          capEl.setAttribute('fill', color);
          capEl.setAttribute('fill-opacity', slots[i].active ? '1' : '0');
        }
      }
      return;
    }
  }

  // Initial mount: sharp 0px bars with staggered spectrum grow-in
  let rectsMarkup = '';
  let liveCapMarkup = '';

  for (let i = 0; i < barCount; i += 1) {
    const m = computeSlotMetrics(slots[i], i);
    const bx = i * stepX + 1;
    const by = vh - 1 - maxBarH;
    const initialScale = reduced ? m.ratio.toFixed(4) : '0.02';

    rectsMarkup += `<rect class="spark-bar" data-target-scale="${m.ratio.toFixed(4)}" x="${bx}" y="${by}" width="${barW}" height="${maxBarH}" fill="${escapeText(m.fill)}" fill-opacity="${m.opacity}" style="transform-origin: ${bx}px ${vh - 1}px; transform: scaleY(${initialScale});" />`;

    if (i === barCount - 1) {
      const capY = vh - 1 - maxBarH * m.ratio;
      liveCapMarkup = `<rect class="spark-live-cap" x="${bx}" y="${f2(Math.max(1, capY - 1.5))}" width="${barW}" height="1.5" fill="${escapeText(color)}" fill-opacity="${slots[i].active ? '1' : '0'}" />`;
    }
  }

  container.innerHTML = `
    <svg class="spark-svg" data-bars="${barCount}" viewBox="0 0 ${vw} ${vh}" preserveAspectRatio="none" width="100%" height="100%" aria-hidden="true" style="display: block; overflow: visible;">
      <line x1="0" y1="${vh - 0.5}" x2="${vw}" y2="${vh - 0.5}" stroke="var(--line-grid)" stroke-width="1" />
      ${rectsMarkup}
      ${liveCapMarkup}
    </svg>
  `;

  if (!reduced) {
    const mountedBars = container.querySelectorAll('rect.spark-bar');
    // Commit scaleY(0.02) initial state before triggering staggered grow animation
    void container.offsetWidth;
    for (let i = 0; i < mountedBars.length; i += 1) {
      const barEl = mountedBars[i];
      const targetScale = barEl.getAttribute('data-target-scale') || '0.1';
      const delayMs = i * 16;
      barEl.style.transition = `transform 520ms cubic-bezier(0.16, 1, 0.3, 1) ${delayMs}ms`;
      barEl.style.transform = `scaleY(${targetScale})`;
    }
  }
}

/**
 * Formats compact play counts for scatter axes & callout labels (e.g. 3.1k, 28.4万).
 * @param {number} value
 * @returns {string}
 */
function formatCompactCount(value) {
  const n = Number(value);
  if (!Number.isFinite(n)) return '0';
  if (n >= 10000) {
    const w = n / 10000;
    return `${w >= 100 ? Math.round(w) : Number(w.toFixed(1))}万`;
  }
  if (n >= 1000) {
    const k = n / 1000;
    return `${k >= 10 ? Math.round(k) : Number(k.toFixed(1))}k`;
  }
  return String(Math.round(n));
}

/**
 * Coerces an arbitrary input to a finite non-negative number (0 for NaN/Infinity/negative).
 * @param {unknown} v
 * @returns {number}
 */
function safeNum(v) {
  const n = Number(v);
  return Number.isFinite(n) && n >= 0 ? n : 0;
}

/**
 * Computes clean "nice" axis maximum and ticks starting at 0.
 * @param {number} maxRaw
 * @param {number} targetTicks
 * @returns {{ max: number, ticks: number[] }}
 */
function buildNiceAxis(maxRaw, targetTicks = 5) {
  const rawMax = Number(maxRaw);
  if (!Number.isFinite(rawMax) || rawMax <= 0) {
    return { max: 5, ticks: [0, 1, 2, 3, 4, 5] };
  }
  const safeMax = Math.max(1, rawMax);
  const rawStep = safeMax / Math.max(2, targetTicks);
  const mag = Math.pow(10, Math.floor(Math.log10(rawStep)));
  const norm = rawStep / mag;
  let stepMult = 1;
  if (norm <= 1) stepMult = 1;
  else if (norm <= 2) stepMult = 2;
  else if (norm <= 2.5) stepMult = 2.5;
  else if (norm <= 5) stepMult = 5;
  else stepMult = 10;
  const step = stepMult * mag;
  if (!Number.isFinite(step) || step <= 0) {
    return { max: 5, ticks: [0, 1, 2, 3, 4, 5] };
  }
  const max = Math.ceil((safeMax * 1.08) / step) * step;
  const ticks = [];
  for (let v = 0; v <= max + step * 0.001 && ticks.length < 32; v += step) {
    ticks.push(Math.round(v));
  }
  return { max, ticks };
}

/**
 * Computes a tight-fit axis domain and clean human ticks starting at 0,
 * avoiding excessive empty dead space at the top/right edges of scatter plots.
 *
 * @param {number} maxRaw
 * @param {{
 *   targetTicks?: number,
 *   headroomRatio?: number,
 *   minHeadroomRatio?: number,
 *   maxOvershootRatio?: number,
 *   integerOnly?: boolean
 * }} [opts]
 * @returns {{ max: number, step: number, ticks: number[] }}
 */
function buildTightAxis(
  maxRaw,
  {
    targetTicks = 5,
    headroomRatio = 0.08,
    minHeadroomRatio = 0.05,
    maxOvershootRatio = 1.15,
    integerOnly = false,
  } = {}
) {
  const rawMax = Number(maxRaw);
  if (!Number.isFinite(rawMax) || rawMax <= 0) {
    return { max: 5, step: 1, ticks: [0, 1, 2, 3, 4, 5] };
  }
  const safeMax = Math.max(1, rawMax);
  const effectiveHeadroom = Math.max(minHeadroomRatio, headroomRatio);
  const paddedMax = safeMax * (1 + effectiveHeadroom);
  const desiredIntervals = Math.max(3, targetTicks);

  const idealStep = paddedMax / desiredIntervals;
  const baseExp = Math.floor(Math.log10(Math.max(1e-6, idealStep)));
  const mults = [1, 2, 2.5, 5];

  let best = null;
  for (let exp = baseExp - 1; exp <= baseExp + 1; exp += 1) {
    const pow = Math.pow(10, exp);
    for (const m of mults) {
      const step = m * pow;
      if (integerOnly && step < 1) continue;
      if (integerOnly && Math.abs(step - Math.round(step)) > 1e-6) continue;

      const ceilMax = Math.ceil(paddedMax / step) * step;
      const canSnap = ceilMax <= safeMax * maxOvershootRatio;
      const domainMax = canSnap ? ceilMax : paddedMax;
      const tickCount = Math.floor((domainMax + step * 1e-6) / step);
      if (tickCount < 2 || tickCount > Math.max(9, desiredIntervals + 3)) continue;

      const countPenalty = Math.abs(tickCount - desiredIntervals) * 1.15;
      const wasteRatio = (domainMax - safeMax) / safeMax;
      const wastePenalty = Math.max(0, wasteRatio - effectiveHeadroom) * 4.5;
      const unsnappedPenalty = canSnap ? 0 : 0.45;
      const lastTick = tickCount * step;
      const tailFrac = (domainMax - lastTick) / domainMax;
      const awkwardTailPenalty = !canSnap && tailFrac > 0 && tailFrac < 0.055 ? 0.65 : 0;

      const score = countPenalty + wastePenalty + unsnappedPenalty + awkwardTailPenalty;
      if (!best || score < best.score) {
        best = { score, step, max: domainMax, tickCount };
      }
    }
  }

  if (!best) {
    const fallback = buildNiceAxis(safeMax, targetTicks);
    const fallbackStep =
      fallback.ticks.length >= 2 ? fallback.ticks[1] - fallback.ticks[0] : fallback.max;
    return { max: fallback.max, step: fallbackStep, ticks: fallback.ticks };
  }

  const ticks = [];
  for (let i = 0; i <= best.tickCount; i += 1) {
    const v = i * best.step;
    ticks.push(integerOnly ? Math.round(v) : Number(v.toFixed(6)));
  }
  return { max: best.max, step: best.step, ticks };
}

/**
 * Truncates long titles cleanly for SVG callout annotations.
 * @param {string} title
 * @param {number} maxChars
 * @returns {string}
 */
function truncateCalloutTitle(title, maxChars = 10) {
  const s = String(title || '').trim();
  if (s.length <= maxChars) return s;
  return `${s.slice(0, maxChars - 1)}…`;
}

/**
 * Formats unix seconds pubdate as MM-DD HH:mm.
 * @param {number} pubdateSec
 * @returns {string}
 */
function formatPubdateShort(pubdateSec) {
  const ts = Number(pubdateSec || 0);
  if (!Number.isFinite(ts) || ts <= 0) return '--';
  const d = new Date(ts * 1000);
  if (Number.isNaN(d.getTime())) return '--';
  return `${pad2(d.getMonth() + 1)}-${pad2(d.getDate())} ${pad2(d.getHours())}:${pad2(d.getMinutes())}`;
}

/**
 * Formats seconds duration as m:ss.
 * @param {number} sec
 * @returns {string}
 */
function formatDurationShort(sec) {
  const s = Math.max(0, Math.round(Number(sec || 0)));
  const m = Math.floor(s / 60);
  const r = s % 60;
  return `${m}:${pad2(r)}`;
}

/** @type {WeakMap<HTMLElement, { ro: ResizeObserver | null, rafId: number }>} */
const benchmarkRegistry = new WeakMap();

/**
 * Disconnects any active ResizeObserver on a launch-benchmark container.
 * @param {HTMLElement | null} container
 */
export function clearLaunchBenchmarkChart(container) {
  if (!container) return;
  const existing = benchmarkRegistry.get(container);
  if (existing?.ro) {
    existing.ro.disconnect();
  }
  if (existing?.rafId) {
    cancelAnimationFrame(existing.rafId);
  }
  benchmarkRegistry.delete(container);
  delete container._benchHighlightBvid;
  delete container._benchClearHighlight;
}

/**
 * Renders the interactive "Same-Age Launch Benchmark" scatter plot inside the video modal.
 * Zero external dependencies, crisp SVG, responsive ResizeObserver, hover HUD & peer click navigation.
 * Supports dual views: "scale" (plays × peak online) and "momentum" (1h like-rate / 1h-relative breakout).
 *
 * @param {HTMLElement} container
 * @param {object} payload
 * @param {{ viewMode?: 'scale' | 'momentum', onSelectVideo?: (bvid: string, title: string) => void, onHoverBvid?: (bvid: string | null) => void }} [options]
 */
export function renderLaunchBenchmarkChart(container, payload, options = {}) {
  if (!container) return;
  clearLaunchBenchmarkChart(container);

  const peers = Array.isArray(payload?.peers) ? payload.peers : [];
  const target = payload?.target || null;
  const allPoints = target ? [...peers, target] : [...peers];

  if (allPoints.length === 0) {
    container.innerHTML =
      '<div class="chart-empty mono">该账号暂无可对标的新稿起量追踪样本（需发布后持续采集）</div>';
    return;
  }

  const viewMode = options.viewMode === 'momentum' ? 'momentum' : 'scale';
  const hoursVal = safeNum(payload?.hours ?? 8);
  const hoursLabel = `${hoursVal > 0 ? hoursVal : 8}h`;
  const isEarlyLikeView = viewMode === 'momentum' && hoursVal <= 1.2;
  const isMultMomentumView = viewMode === 'momentum' && hoursVal > 1.2;

  const toFiniteOrNull = (val) => {
    if (val == null || val === '') return null;
    const n = Number(val);
    return Number.isFinite(n) ? n : null;
  };
  const formatDecimalTick = (val) => {
    const n = Number(val || 0);
    if (!Number.isFinite(n) || Math.abs(n) < 1e-9) return '0';
    if (Math.abs(n - Math.round(n)) < 1e-4) return String(Math.round(n));
    if (Math.abs(n * 10 - Math.round(n * 10)) < 1e-3) return n.toFixed(1);
    return n.toFixed(2);
  };

  const validRawPoints = [];
  for (const p of allPoints) {
    if (isEarlyLikeView) {
      const xv = toFiniteOrNull(p.checkpoint_play);
      const yv = toFiniteOrNull(p.checkpoint_like_rate);
      if (xv != null && xv >= 0 && yv != null && yv >= 0) {
        validRawPoints.push({ raw: p, xVal: xv, yVal: yv });
      }
    } else if (isMultMomentumView) {
      const xv = toFiniteOrNull(p.play_mult_vs_1h);
      const yv = toFiniteOrNull(p.online_mult_vs_1h);
      if (xv != null && xv >= 0 && yv != null && yv >= 0) {
        validRawPoints.push({ raw: p, xVal: xv, yVal: yv });
      }
    } else {
      validRawPoints.push({
        raw: p,
        xVal: safeNum(p.checkpoint_play),
        yVal: safeNum(p.checkpoint_max_online),
      });
    }
  }

  if (validRawPoints.length === 0) {
    container.innerHTML =
      '<div class="chart-empty mono">当前节点暂无足够 1h 基线/点赞样本，请切换「规模」视图</div>';
    return;
  }

  const thresholds = payload?.thresholds || {};
  const toNonNegThreshold = (val) => {
    const n = toFiniteOrNull(val);
    return n != null && n >= 0 ? n : null;
  };
  const hitZoneMinPlay = toNonNegThreshold(thresholds.hit_zone_min_play);
  const hitZoneMinOnline = toNonNegThreshold(thresholds.hit_zone_min_online);
  const hitZoneMinPlayMult = toNonNegThreshold(thresholds.hit_zone_min_play_mult);
  const hitZoneMinOnlineMult = toNonNegThreshold(thresholds.hit_zone_min_online_mult);
  const hitZoneMinLikeRate = toNonNegThreshold(thresholds.hit_zone_min_like_rate);
  const onSelectVideo = typeof options.onSelectVideo === 'function' ? options.onSelectVideo : null;

  const tierColors = {
    target: 'var(--sig-pink)',
    hit: 'var(--sig-emerald)',
    mid: 'var(--sig-amber)',
    low: 'var(--text-muted)',
  };
  const getTierColor = (tier, fallback = tierColors.low) =>
    Object.prototype.hasOwnProperty.call(tierColors, tier) ? tierColors[tier] : fallback;
  const getSafeTierClass = (tier) =>
    Object.prototype.hasOwnProperty.call(tierColors, tier) ? tier : 'low';

  const measureBox = () => {
    const rect = container.getBoundingClientRect();
    const rawW = Math.round(container.clientWidth || rect.width || 0);
    const rawH = Math.round(container.clientHeight || rect.height || 0);
    const W = Math.max(280, rawW > 0 ? rawW : 680);
    const fallbackH = W < 460 ? 252 : W < 680 ? 296 : 360;
    const H = Math.max(220, Math.min(760, rawH >= 180 ? rawH : fallbackH));
    return { W, H, rawW, rawH };
  };

  const draw = () => {
    const { W, H } = measureBox();
    const pad = { l: viewMode === 'momentum' ? 62 : 58, r: 24, t: 18, b: 46 };
    const ch = Math.max(110, H - pad.t - pad.b);

    let maxXRaw = isMultMomentumView ? 2 : 1000;
    let maxYRaw = isMultMomentumView ? 1.5 : isEarlyLikeView ? 5 : 10;
    for (const item of validRawPoints) {
      if (item.xVal > maxXRaw) maxXRaw = item.xVal;
      if (item.yVal > maxYRaw) maxYRaw = item.yVal;
    }

    const fmtXTick = (v) => {
      if (isMultMomentumView) return v === 0 ? '0' : `${formatDecimalTick(v)}×`;
      return v === 0 ? '0' : formatCompactCount(v);
    };
    const fmtYTick = (v) => {
      if (isEarlyLikeView) return v === 0 ? '0%' : `${formatDecimalTick(v)}%`;
      if (isMultMomentumView) return v === 0 ? '0' : `${formatDecimalTick(v)}×`;
      return String(v);
    };
    const fmtXTarget = (v) => {
      if (isMultMomentumView) return `${Number(v).toFixed(1)}×`;
      return formatCompactCount(v);
    };
    const fmtYTarget = (v) => {
      if (isEarlyLikeView) return `${Number(v).toFixed(1)}%`;
      if (isMultMomentumView) return `${Number(v).toFixed(2)}×`;
      return String(Math.round(Number(v || 0)));
    };

    const yAxis = buildTightAxis(maxYRaw, {
      targetTicks: H >= 480 ? 7 : H >= 380 ? 6 : H < 270 ? 4 : 5,
      headroomRatio: 0.085,
      minHeadroomRatio: Math.max(0.065, 22 / ch),
      maxOvershootRatio: 1.17,
      integerOnly: viewMode === 'scale',
    });

    // Reserve left margin dynamically so Y ticks & target pin never crowd the rotated Y-axis title
    let maxYLabelW = 24;
    for (const yv of yAxis.ticks) {
      const tw = estimateSvgTextWidth(fmtYTick(yv), 10.5);
      if (tw > maxYLabelW) maxYLabelW = tw;
    }
    const targetRawItem = validRawPoints.find((item) => item.raw?.is_target) || null;
    if (targetRawItem) {
      const tyPillW = Math.max(24, estimateSvgTextWidth(fmtYTarget(targetRawItem.yVal), 10) + 8);
      if (tyPillW > maxYLabelW) maxYLabelW = tyPillW;
    }
    const yTitleX = 16;
    pad.l = Math.max(pad.l, Math.min(92, Math.ceil(yTitleX + 12 + maxYLabelW + 10)));

    const cw = Math.max(120, W - pad.l - pad.r);
    const xAxis = buildTightAxis(maxXRaw, {
      targetTicks: W < 440 ? 4 : W < 620 ? 5 : W < 820 ? 6 : 7,
      headroomRatio: 0.055,
      minHeadroomRatio: Math.max(0.045, 16 / cw),
      maxOvershootRatio: 1.12,
      integerOnly: !isMultMomentumView,
    });
    const mapX = (v) => pad.l + (safeNum(v) / xAxis.max) * cw;
    const mapY = (v) => pad.t + ch - (safeNum(v) / yAxis.max) * ch;

    const plotted = validRawPoints.map(({ raw: p, xVal, yVal }, idx) => {
      const cleanPlay = safeNum(p.checkpoint_play);
      const cleanOnl = safeNum(p.checkpoint_max_online);
      return {
        ...p,
        checkpoint_play: cleanPlay,
        checkpoint_max_online: cleanOnl,
        final_play: safeNum(p.final_play),
        like_rate: safeNum(p.like_rate),
        age_hours: safeNum(p.age_hours),
        _xVal: xVal,
        _yVal: yVal,
        _idx: idx,
        _cx: mapX(xVal),
        _cy: mapY(yVal),
      };
    });
    const targetPlotted = plotted.find((p) => p.is_target) || null;
    const targetX = targetPlotted ? targetPlotted._cx : null;
    const targetY = targetPlotted ? targetPlotted._cy : null;

    // Build SVG layers (crisp axes + tight gridlines + subtle outer bounds)
    let gridMarkup = `
      <rect x="${pad.l}" y="${pad.t}" width="${f2(cw)}" height="${f2(ch)}"
            fill="none" stroke="var(--line-subtle)" stroke-width="1" />
      <line x1="${pad.l}" y1="${H - pad.b}" x2="${W - pad.r}" y2="${H - pad.b}"
            stroke="var(--line-grid)" stroke-width="1" />
      <line x1="${pad.l}" y1="${pad.t}" x2="${pad.l}" y2="${H - pad.b}"
            stroke="var(--line-grid)" stroke-width="1" />
    `;
    for (const xv of xAxis.ticks) {
      const xx = mapX(xv);
      if (xv > 0) {
        gridMarkup += `<line x1="${f2(xx)}" y1="${pad.t}" x2="${f2(xx)}" y2="${H - pad.b}" stroke="var(--line-grid)" stroke-width="1" stroke-dasharray="2 3" />`;
      }
      const skipTickLabel = targetX != null && xv > 0 && Math.abs(xx - targetX) < 38;
      if (!skipTickLabel) {
        gridMarkup += `<text x="${f2(xx)}" y="${H - pad.b + 16}" text-anchor="middle" class="bench-axis-text">${escapeText(fmtXTick(xv))}</text>`;
      }
    }
    for (const yv of yAxis.ticks) {
      const yy = mapY(yv);
      if (yv > 0) {
        gridMarkup += `<line x1="${pad.l}" y1="${f2(yy)}" x2="${W - pad.r}" y2="${f2(yy)}" stroke="var(--line-grid)" stroke-width="1" stroke-dasharray="2 3" />`;
      }
      const skipTickLabel = targetY != null && yv > 0 && Math.abs(yy - targetY) < 19;
      if (!skipTickLabel) {
        gridMarkup += `<text x="${pad.l - 8}" y="${f2(yy + 3.5)}" text-anchor="end" class="bench-axis-text">${escapeText(fmtYTick(yv))}</text>`;
      }
    }

    // Subtle 1.0x reference line in >1.2h momentum view ("在线反超首小时")
    let refLabelBox = null;
    if (isMultMomentumView && yAxis.max > 1.02) {
      const refY = mapY(1.0);
      const refText = '1.0× 在线反超首小时';
      const refW = estimateSvgTextWidth(refText, 9.5) + 8;
      const refX = W - pad.r - 5;
      const labelAbove = refY - pad.t > 18;
      const textY = labelAbove ? refY - 4 : refY + 12;
      refLabelBox = {
        x1: refX - refW,
        y1: textY - 11,
        x2: refX + 2,
        y2: textY + 2,
      };
      gridMarkup += `
        <line x1="${pad.l}" y1="${f2(refY)}" x2="${W - pad.r}" y2="${f2(refY)}"
              stroke="var(--sig-cyan)" stroke-opacity="0.48" stroke-width="1" stroke-dasharray="5 3" />
        <text x="${f2(refX)}" y="${f2(textY)}" text-anchor="end" class="bench-ref-text">${escapeText(refText)}</text>
      `;
    }

    // Target coordinate pins right on the axes (Bloomberg/TradingView style precision ticks)
    if (targetPlotted) {
      const txLbl = fmtXTarget(targetPlotted._xVal);
      const txW = Math.max(30, estimateSvgTextWidth(txLbl, 10) + 10);
      const txRectX = Math.max(pad.l, Math.min(W - pad.r - txW, targetPlotted._cx - txW / 2));
      gridMarkup += `
        <g class="bench-axis-target-tick" pointer-events="none">
          <rect x="${f2(txRectX)}" y="${f2(H - pad.b + 4)}" width="${f2(txW)}" height="16" fill="var(--sig-pink-dim)" stroke="var(--sig-pink)" stroke-width="0.9" />
          <text x="${f2(txRectX + txW / 2)}" y="${f2(H - pad.b + 15.5)}" text-anchor="middle" class="bench-axis-target-text">${escapeText(txLbl)}</text>
        </g>
      `;

      const tyLbl = fmtYTarget(targetPlotted._yVal);
      const tyW = Math.max(24, estimateSvgTextWidth(tyLbl, 10) + 8);
      const tyRectY = Math.max(pad.t, Math.min(H - pad.b - 16, targetPlotted._cy - 8));
      gridMarkup += `
        <g class="bench-axis-target-tick" pointer-events="none">
          <rect x="${f2(pad.l - tyW - 5)}" y="${f2(tyRectY)}" width="${f2(tyW)}" height="16" fill="var(--sig-pink-dim)" stroke="var(--sig-pink)" stroke-width="0.9" />
          <text x="${f2(pad.l - tyW / 2 - 5)}" y="${f2(tyRectY + 11.5)}" text-anchor="middle" class="bench-axis-target-text">${escapeText(tyLbl)}</text>
        </g>
      `;
    }

    // Axis titles
    const xAxisTitle = isMultMomentumView
      ? `相对 1h 播放倍增 (${hoursLabel} / 1h)`
      : isEarlyLikeView
        ? `首小时播放底盘 (${hoursLabel})`
        : `发布后 ${hoursLabel} 播放量`;
    const yAxisTitle = isMultMomentumView
      ? '相对 1h 峰值在线倍率'
      : isEarlyLikeView
        ? '首小时点赞率 (%)'
        : `${hoursLabel} 内最高在线`;
    gridMarkup += `<text x="${f2(pad.l + cw / 2)}" y="${H - 10}" text-anchor="middle" class="bench-axis-title">${escapeText(xAxisTitle)}</text>`;
    gridMarkup += `<text x="${yTitleX}" y="${f2(pad.t + ch / 2)}" text-anchor="middle" transform="rotate(-90 ${yTitleX} ${f2(pad.t + ch / 2)})" class="bench-axis-title">${escapeText(yAxisTitle)}</text>`;

    // Hit threshold zone box with collision-aware badge placement
    const zoneMinX = isMultMomentumView ? hitZoneMinPlayMult : hitZoneMinPlay;
    const zoneMinY = isMultMomentumView
      ? hitZoneMinOnlineMult
      : isEarlyLikeView
        ? hitZoneMinLikeRate
        : hitZoneMinOnline;
    let zoneMarkup = '';
    let zoneLabelBox = null;
    if (
      zoneMinX != null &&
      zoneMinY != null &&
      zoneMinX < xAxis.max &&
      zoneMinY < yAxis.max
    ) {
      const zx = mapX(zoneMinX);
      const zy = pad.t;
      const zw = Math.max(12, W - pad.r - zx);
      const zh = Math.max(12, mapY(zoneMinY) - pad.t);
      let zoneText = '爆款门槛';
      if (isMultMomentumView) {
        zoneText =
          zw > 275
            ? `破圈动量门槛区（≥${zoneMinX.toFixed(1)}× 播 · ≥${zoneMinY.toFixed(2)}× 在线）`
            : zw > 135
              ? `破圈区 ≥${zoneMinX.toFixed(1)}× / ${zoneMinY.toFixed(2)}×`
              : '破圈门槛';
      } else if (isEarlyLikeView) {
        zoneText =
          zw > 275
            ? `爆款首小时门槛（≥${formatCompactCount(zoneMinX)} 播 · ≥${zoneMinY.toFixed(1)}% 赞率）`
            : zw > 135
              ? `爆款门槛 ≥${formatCompactCount(zoneMinX)} / ${zoneMinY.toFixed(1)}%`
              : '爆款门槛';
      } else {
        zoneText =
          zw > 275
            ? `历史爆款 ${hoursLabel} 门槛区（≥${formatCompactCount(zoneMinX)} 播 · ≥${zoneMinY} 在线）`
            : zw > 135
              ? `爆款门槛 ≥${formatCompactCount(zoneMinX)} / ${zoneMinY}在线`
              : '爆款门槛';
      }
      const zLblW = Math.max(0, Math.min(zw - 12, estimateSvgTextWidth(zoneText, 10) + 12));
      const zLblH = 17;
      const showZoneBadge = zw >= 36 && zLblW >= 24;

      let zoneBadgeMarkup = '';
      if (showZoneBadge) {
        const leftCandidate = {
          x1: zx + 6,
          y1: zy + 5,
          x2: zx + 6 + zLblW,
          y2: zy + 5 + zLblH,
        };
        const rightCandidate = {
          x1: W - pad.r - 6 - zLblW,
          y1: zy + 5,
          x2: W - pad.r - 6,
          y2: zy + 5 + zLblH,
        };
        const countDotHits = (box) =>
          plotted.reduce(
            (acc, p) =>
              acc +
              (p._cx + 10 > box.x1 && p._cx - 10 < box.x2 && p._cy + 10 > box.y1 && p._cy - 10 < box.y2
                ? 1
                : 0),
            0
          );
        const pickedZoneBox =
          zw > zLblW + 24 && countDotHits(leftCandidate) > countDotHits(rightCandidate)
            ? rightCandidate
            : leftCandidate;
        zoneLabelBox = pickedZoneBox;
        zoneBadgeMarkup = `
          <g class="bench-zone-badge" pointer-events="none">
            <rect x="${f2(pickedZoneBox.x1)}" y="${f2(pickedZoneBox.y1)}" width="${f2(pickedZoneBox.x2 - pickedZoneBox.x1)}" height="${zLblH}"
                  fill="var(--bg-surface)" fill-opacity="0.86" stroke="var(--sig-emerald)" stroke-opacity="0.28" stroke-width="0.8" />
            <text x="${f2(pickedZoneBox.x1 + 6)}" y="${f2(pickedZoneBox.y1 + 12)}" text-anchor="start" class="bench-zone-text">${escapeText(zoneText)}</text>
          </g>
        `;
      }

      zoneMarkup = `
        <rect x="${f2(zx)}" y="${f2(zy)}" width="${f2(zw)}" height="${f2(zh)}"
              fill="var(--sig-emerald)" fill-opacity="0.065"
              stroke="var(--sig-emerald)" stroke-opacity="0.38" stroke-width="1" stroke-dasharray="4 3" />
        ${zoneBadgeMarkup}
      `;
    }

    // Choose up to 4 representative callouts (target + top 2 hits + closest peer)
    const calloutItems = [];
    if (targetPlotted) {
      const targetPrefix = targetPlotted.reached_checkpoint
        ? '★ 当前稿件'
        : `★ 当前(${targetPlotted.age_hours}h)`;
      let targetMetricsTag = `${formatCompactCount(targetPlotted.checkpoint_play)} / 在线${targetPlotted.checkpoint_max_online}`;
      if (isMultMomentumView) {
        targetMetricsTag = `${targetPlotted._xVal.toFixed(1)}×播 / ${targetPlotted._yVal.toFixed(2)}×在线`;
      } else if (isEarlyLikeView) {
        targetMetricsTag = `${formatCompactCount(targetPlotted._xVal)} / 赞率${targetPlotted._yVal.toFixed(1)}%`;
      }
      calloutItems.push({
        pt: targetPlotted,
        text: `${targetPrefix} · ${targetMetricsTag}`,
        isTarget: true,
      });
    }

    const peerPlotted = plotted.filter((p) => !p.is_target);
    const hitsSorted = peerPlotted
      .filter((p) => p.tier === 'hit')
      .sort((a, b) => Number(b.final_play || 0) - Number(a.final_play || 0));
    const addedBvids = new Set(targetPlotted ? [targetPlotted.bvid] : []);

    for (const hPt of hitsSorted.slice(0, 2)) {
      if (!addedBvids.has(hPt.bvid)) {
        addedBvids.add(hPt.bvid);
        calloutItems.push({
          pt: hPt,
          text: `${truncateCalloutTitle(hPt.title, 8)} ${formatCompactCount(hPt.final_play)}`,
          isTarget: false,
        });
      }
    }

    if (targetPlotted && peerPlotted.length > 0 && W >= 440) {
      let nearest = null;
      let bestDist = Infinity;
      for (const p of peerPlotted) {
        if (addedBvids.has(p.bvid)) continue;
        const dx = (p._cx - targetPlotted._cx) / cw;
        const dy = (p._cy - targetPlotted._cy) / ch;
        const dist = Math.hypot(dx, dy);
        if (dist < bestDist) {
          bestDist = dist;
          nearest = p;
        }
      }
      if (nearest && bestDist < 0.28) {
        addedBvids.add(nearest.bvid);
        calloutItems.push({
          pt: nearest,
          text: `相似: ${truncateCalloutTitle(nearest.title, 7)} (${formatCompactCount(nearest.final_play)})`,
          isTarget: false,
        });
      }
    }

    // Place labels with edge-aware candidate ordering & CJK-accurate bounding boxes
    const placedBoxes = [];
    for (const p of plotted) {
      const rPad = p.is_target ? 13 : 8;
      placedBoxes.push({ x1: p._cx - rPad, y1: p._cy - rPad, x2: p._cx + rPad, y2: p._cy + rPad });
    }
    if (zoneLabelBox) {
      placedBoxes.push({
        x1: zoneLabelBox.x1 - 3,
        y1: zoneLabelBox.y1 - 2,
        x2: zoneLabelBox.x2 + 3,
        y2: zoneLabelBox.y2 + 3,
      });
    }
    if (refLabelBox) {
      placedBoxes.push(refLabelBox);
    }

    const overlaps = (box) => {
      if (
        box.x1 < pad.l + 3 ||
        box.x2 > W - pad.r - 3 ||
        box.y1 < pad.t + 3 ||
        box.y2 > H - pad.b - 3
      ) {
        return true;
      }
      for (const b of placedBoxes) {
        if (box.x1 < b.x2 && box.x2 > b.x1 && box.y1 < b.y2 && box.y2 > b.y1) {
          return true;
        }
      }
      return false;
    };

    const buildCandidatesForPoint = (pt) => {
      const nearRight = pt._cx > pad.l + cw * 0.66;
      const nearTop = pt._cy < pad.t + ch * 0.26;
      const rightFirst = [
        [14, nearTop ? 15 : -4, 'start'],
        [14, nearTop ? -4 : 16, 'start'],
        [-14, nearTop ? 15 : -4, 'end'],
        [-14, nearTop ? -4 : 16, 'end'],
        [18, nearTop ? 28 : -18, 'start'],
        [-18, nearTop ? 28 : -18, 'end'],
        [24, nearTop ? -18 : 28, 'start'],
        [-24, nearTop ? -18 : 28, 'end'],
        [42, -16, 'start'],
        [-42, -16, 'end'],
        [42, 22, 'start'],
        [-42, 22, 'end'],
      ];
      const leftFirst = [
        [-14, nearTop ? 15 : -4, 'end'],
        [-14, nearTop ? -4 : 16, 'end'],
        [-18, nearTop ? 28 : -18, 'end'],
        [-24, nearTop ? -18 : 28, 'end'],
        [14, nearTop ? 15 : -4, 'start'],
        [14, nearTop ? -4 : 16, 'start'],
        [-42, -16, 'end'],
        [-42, 22, 'end'],
        [18, nearTop ? 28 : -18, 'start'],
        [42, 22, 'start'],
      ];
      return nearRight ? leftFirst : rightFirst;
    };

    let calloutsMarkup = '';
    for (const item of calloutItems) {
      const fontSize = item.isTarget ? 11 : 10.5;
      const padX = item.isTarget ? 7 : 5;
      const pillH = item.isTarget ? 20 : 17;
      const estW = Math.min(238, Math.ceil(estimateSvgTextWidth(item.text, fontSize) + padX * 2 + 2));

      let chosen = null;
      const candidates = buildCandidatesForPoint(item.pt);
      for (const [dx, dy, anchor] of candidates) {
        const tx = item.pt._cx + dx;
        const ty = item.pt._cy + dy;
        const rx = anchor === 'start' ? tx : tx - estW;
        const ry = ty - (item.isTarget ? 14 : 12);
        const box = { x1: rx, y1: ry, x2: rx + estW, y2: ry + pillH };
        if (!overlaps(box)) {
          chosen = { tx, ty, rx, ry, anchor, box };
          break;
        }
      }

      // Always place target callout even if tight, clamping inside plot bounds
      if (!chosen && item.isTarget) {
        const anchor = item.pt._cx > pad.l + cw * 0.56 ? 'end' : 'start';
        const rawRx = anchor === 'start' ? item.pt._cx + 16 : item.pt._cx - 16 - estW;
        const rx = Math.max(pad.l + 4, Math.min(W - pad.r - estW - 4, rawRx));
        const ry = Math.max(pad.t + 4, Math.min(H - pad.b - pillH - 4, item.pt._cy - 10));
        const tx = anchor === 'start' ? rx : rx + estW;
        const ty = ry + 14;
        chosen = { tx, ty, rx, ry, anchor, box: { x1: rx, y1: ry, x2: rx + estW, y2: ry + pillH } };
      }
      if (!chosen) continue;

      placedBoxes.push({
        x1: chosen.box.x1 - 2,
        y1: chosen.box.y1 - 2,
        x2: chosen.box.x2 + 2,
        y2: chosen.box.y2 + 2,
      });

      const anchorX = chosen.anchor === 'start' ? chosen.rx : chosen.rx + estW;
      const midY = chosen.ry + pillH / 2;
      const lineDist = Math.hypot(anchorX - item.pt._cx, midY - item.pt._cy);
      if (lineDist > 15) {
        calloutsMarkup += `<line x1="${f2(item.pt._cx)}" y1="${f2(item.pt._cy)}" x2="${f2(anchorX)}" y2="${f2(midY)}" stroke="${item.isTarget ? 'var(--sig-pink)' : 'var(--text-muted)'}" stroke-width="${item.isTarget ? '1.3' : '1'}" stroke-dasharray="${item.isTarget ? 'none' : '2 2'}" opacity="${item.isTarget ? '0.9' : '0.58'}" />`;
      }

      if (item.isTarget) {
        calloutsMarkup += `
          <g class="bench-target-pill">
            <rect x="${f2(chosen.rx)}" y="${f2(chosen.ry)}" width="${f2(estW)}" height="${pillH}" fill="var(--bg-elevated)" stroke="var(--sig-pink)" stroke-width="1.2" />
            <text x="${f2(chosen.rx + estW / 2)}" y="${f2(chosen.ry + 14)}" text-anchor="middle" class="bench-callout-target">${escapeText(item.text)}</text>
          </g>
        `;
      } else {
        calloutsMarkup += `
          <g class="bench-peer-callout" pointer-events="none">
            <rect x="${f2(chosen.rx)}" y="${f2(chosen.ry)}" width="${f2(estW)}" height="${pillH}" fill="var(--bg-surface)" fill-opacity="0.86" />
            <text x="${f2(chosen.rx + padX)}" y="${f2(chosen.ry + 12)}" text-anchor="start" class="bench-callout-peer">${escapeText(item.text)}</text>
          </g>
        `;
      }
    }

    // Points markup (low -> mid -> hit -> target reticle on top, crisp surface stroke for cluster separation)
    const drawOrder = { low: 0, mid: 1, hit: 2, target: 3 };
    const getDrawOrder = (p) => {
      const k = p.is_target ? 'target' : p.tier;
      return Object.prototype.hasOwnProperty.call(drawOrder, k) ? drawOrder[k] : 0;
    };
    const sortedPlotted = [...plotted].sort((a, b) => getDrawOrder(a) - getDrawOrder(b));
    let dotsMarkup = '';
    for (const p of sortedPlotted) {
      const col = getTierColor(p.tier);
      const r = p.is_target ? 6.5 : p.tier === 'hit' ? 5.3 : 4.4;
      if (p.is_target) {
        const cx = p._cx;
        const cy = p._cy;
        dotsMarkup += `
          <g class="bench-target-ref-lines" pointer-events="none">
            <line x1="${pad.l}" y1="${f2(cy)}" x2="${f2(cx)}" y2="${f2(cy)}" stroke="${col}" stroke-opacity="0.38" stroke-width="1" stroke-dasharray="3 3" />
            <line x1="${f2(cx)}" y1="${f2(cy)}" x2="${f2(cx)}" y2="${H - pad.b}" stroke="${col}" stroke-opacity="0.38" stroke-width="1" stroke-dasharray="3 3" />
          </g>
          <g class="bench-dot-group is-target" data-idx="${p._idx}" data-bvid="${escapeText(p.bvid || '')}">
            <circle class="bench-target-halo" cx="${f2(cx)}" cy="${f2(cy)}" r="14.5" fill="${col}" fill-opacity="0.2" />
            <circle cx="${f2(cx)}" cy="${f2(cy)}" r="10" fill="none" stroke="${col}" stroke-width="1.35" stroke-dasharray="3 2" />
            <polygon points="${f2(cx)},${f2(cy - r - 1.2)} ${f2(cx + r + 1.2)},${f2(cy)} ${f2(cx)},${f2(cy + r + 1.2)} ${f2(cx - r - 1.2)},${f2(cy)}" fill="${col}" stroke="var(--bg-surface)" stroke-width="1.8" />
          </g>
        `;
      } else {
        const opacity = p.tier === 'low' ? '0.72' : '0.94';
        dotsMarkup += `
          <g class="bench-dot-group is-peer" data-idx="${p._idx}" data-bvid="${escapeText(p.bvid || '')}" role="button" tabindex="-1">
            <circle class="bench-dot" cx="${f2(p._cx)}" cy="${f2(p._cy)}" r="${r}" fill="${col}" fill-opacity="${opacity}" stroke="var(--bg-surface)" stroke-width="1.35" />
          </g>
        `;
      }
    }

    const svgAriaLabel =
      viewMode === 'momentum'
        ? '破圈动量对标散点图'
        : '同龄起量位置对标散点图';

    container.innerHTML = `
      <div class="bench-canvas-wrap">
        <svg class="bench-svg" viewBox="0 0 ${W} ${H}" width="100%" height="100%" preserveAspectRatio="xMidYMid meet" role="img" aria-label="${escapeText(svgAriaLabel)}">
          <g class="bench-grid-layer">${gridMarkup}</g>
          <g class="bench-zone-layer">${zoneMarkup}</g>
          <g class="bench-crosshair-layer" style="display:none">
            <line class="bench-guide-x" x1="${pad.l}" y1="0" x2="${W - pad.r}" y2="0" stroke="var(--line-strong)" stroke-width="1" stroke-dasharray="2 2" />
            <line class="bench-guide-y" x1="0" y1="${pad.t}" x2="0" y2="${H - pad.b}" stroke="var(--line-strong)" stroke-width="1" stroke-dasharray="2 2" />
            <circle class="bench-focus-ring" cx="0" cy="0" r="9.5" fill="none" stroke="var(--sig-cyan)" stroke-width="1.6" />
          </g>
          <g class="bench-dots-layer">${dotsMarkup}</g>
          <g class="bench-callouts-layer">${calloutsMarkup}</g>
        </svg>
        <div class="bench-hud hidden" aria-hidden="true"></div>
      </div>
    `;

    const wrap = container.querySelector('.bench-canvas-wrap');
    const svg = container.querySelector('svg.bench-svg');
    const crosshairLayer = container.querySelector('.bench-crosshair-layer');
    const guideX = container.querySelector('.bench-guide-x');
    const guideY = container.querySelector('.bench-guide-y');
    const focusRing = container.querySelector('.bench-focus-ring');
    const hud = container.querySelector('.bench-hud');
    if (!wrap || !svg || !hud) return;

    const onHoverBvid = typeof options.onHoverBvid === 'function' ? options.onHoverBvid : null;
    const byBvid = new Map(plotted.map((p) => [String(p.bvid || ''), p]));
    let activePoint = null;

    const findNearest = (clientX, clientY) => {
      const sRect = svg.getBoundingClientRect();
      const px = ((clientX - sRect.left) / Math.max(1, sRect.width)) * W;
      const py = ((clientY - sRect.top) / Math.max(1, sRect.height)) * H;
      let best = null;
      let bestD = 26;
      for (const p of plotted) {
        const d = Math.hypot(p._cx - px, p._cy - py);
        if (d < bestD) {
          bestD = d;
          best = p;
        }
      }
      return best;
    };

    const showCrosshairOnly = (pt) => {
      if (!crosshairLayer || !guideX || !guideY || !focusRing || !pt) return;
      crosshairLayer.style.display = '';
      guideX.setAttribute('y1', f2(pt._cy));
      guideX.setAttribute('y2', f2(pt._cy));
      guideY.setAttribute('x1', f2(pt._cx));
      guideY.setAttribute('x2', f2(pt._cx));
      focusRing.setAttribute('cx', f2(pt._cx));
      focusRing.setAttribute('cy', f2(pt._cy));
      focusRing.setAttribute('stroke', getTierColor(pt.tier, 'var(--sig-cyan)'));
    };

    const showHud = (pt, { fromRail = false } = {}) => {
      activePoint = pt;
      showCrosshairOnly(pt);
      if (!fromRail && onHoverBvid) onHoverBvid(pt.bvid || null);

      const tierLabelMap = {
        target: pt.reached_checkpoint ? '当前视频' : `当前视频（仅 ${pt.age_hours}h）`,
        hit: '爆款档',
        mid: '中热档',
        low: '平淡档',
      };
      const tierLabel = Object.prototype.hasOwnProperty.call(tierLabelMap, pt.tier)
        ? tierLabelMap[pt.tier]
        : '';
      const cpLabel = pt.reached_checkpoint ? `${hoursLabel}` : `${pt.checkpoint_actual_hours}h`;
      const finalLabel = pt.play_count_7d != null && pt.age_hours >= 168 ? '7日播放' : '累计终播';
      const cpLikeRate = toFiniteOrNull(pt.checkpoint_like_rate);
      const overallLikeRate = toFiniteOrNull(pt.like_rate);
      const playMult = toFiniteOrNull(pt.play_mult_vs_1h);
      const onlMult = toFiniteOrNull(pt.online_mult_vs_1h);
      const mlrRet = toFiniteOrNull(pt.mlr_1_4h_retention);
      const fc = pt.is_target && payload?.forecast ? payload.forecast : null;

      const hudRows = [
        `<span>${escapeText(cpLabel)} 累计播放</span><strong>${safeNum(pt.checkpoint_play).toLocaleString('zh-CN')}</strong>`,
        `<span>${escapeText(cpLabel)} 最高在线</span><strong>${safeNum(pt.checkpoint_max_online).toLocaleString('zh-CN')}</strong>`,
      ];

      if (cpLikeRate != null) {
        hudRows.push(`<span>${escapeText(cpLabel)} 点赞率</span><strong>${cpLikeRate.toFixed(1)}%</strong>`);
      } else if (overallLikeRate != null) {
        hudRows.push(`<span>点赞率</span><strong>${overallLikeRate.toFixed(1)}%</strong>`);
      }

      if (playMult != null || onlMult != null) {
        const multParts = [];
        if (playMult != null) multParts.push(`${playMult.toFixed(1)}×播`);
        if (onlMult != null) multParts.push(`${onlMult.toFixed(2)}×在线`);
        hudRows.push(`<span>相对 1h 倍增</span><strong>${escapeText(multParts.join(' · '))}</strong>`);
      }

      if (mlrRet != null) {
        hudRows.push(`<span>1–4h 点赞保持</span><strong>${Math.round(mlrRet * 100)}%</strong>`);
      }

      if (fc && !fc.is_settled) {
        const p50Txt = formatCompactCount(safeNum(fc.pred_p50));
        const probTxt = Math.round(safeNum(fc.hit_probability));
        hudRows.push(
          `<span>${fc.is_backtest ? '72h 回测预测' : '72h 预测中位'}</span><strong>${escapeText(p50Txt)}（爆率 ${probTxt}%）</strong>`
        );
        if (fc.is_backtest && safeNum(fc.actual_final_play) > 0) {
          hudRows.push(
            `<span>实测终播</span><strong>${safeNum(fc.actual_final_play).toLocaleString('zh-CN')}</strong>`
          );
        }
      } else {
        hudRows.push(
          `<span>${escapeText(finalLabel)}</span><strong>${safeNum(pt.final_play).toLocaleString('zh-CN')}</strong>`
        );
      }

      hud.innerHTML = `
        <div class="bench-hud-head">
          <span class="bench-hud-badge is-${escapeText(getSafeTierClass(pt.tier))} mono">${escapeText(tierLabel)}</span>
          <span class="bench-hud-meta mono">${escapeText(formatPubdateShort(pt.pubdate))} · ${escapeText(formatDurationShort(pt.duration))}</span>
        </div>
        <div class="bench-hud-title">${escapeText(pt.title)}</div>
        <div class="bench-hud-grid mono">
          ${hudRows.join('')}
        </div>
        ${!pt.is_target && onSelectVideo ? '<div class="bench-hud-hint mono">点击切换到该视频趋势 ↗</div>' : ''}
      `;
      hud.classList.remove('hidden');

      const sRect = svg.getBoundingClientRect();
      const scaleX = sRect.width / W;
      const scaleY = sRect.height / H;
      const dotX = pt._cx * scaleX;
      const dotY = pt._cy * scaleY;
      const hudW = hud.offsetWidth || 228;
      const hudH = hud.offsetHeight || 130;
      const left =
        dotX + 14 + hudW <= sRect.width - 6
          ? dotX + 14
          : Math.max(6, dotX - hudW - 14);
      const top = Math.max(6, Math.min(sRect.height - hudH - 6, dotY - hudH * 0.45));
      hud.style.transform = `translate3d(${Math.round(left)}px, ${Math.round(top)}px, 0)`;
      svg.style.cursor = !pt.is_target && onSelectVideo ? 'pointer' : 'crosshair';
    };

    const hideHud = ({ fromRail = false } = {}) => {
      activePoint = null;
      if (crosshairLayer) crosshairLayer.style.display = 'none';
      hud.classList.add('hidden');
      svg.style.cursor = 'default';
      if (!fromRail && onHoverBvid) onHoverBvid(null);
    };

    container._benchHighlightBvid = (bvid) => {
      const pt = byBvid.get(String(bvid || ''));
      if (pt) {
        showHud(pt, { fromRail: true });
      } else {
        hideHud({ fromRail: true });
      }
    };
    container._benchClearHighlight = () => hideHud({ fromRail: true });

    svg.addEventListener('pointermove', (ev) => {
      const nearest = findNearest(ev.clientX, ev.clientY);
      if (nearest) {
        showHud(nearest);
      } else {
        hideHud();
      }
    });
    svg.addEventListener('pointerleave', () => hideHud());
    svg.addEventListener('click', (ev) => {
      const clicked = findNearest(ev.clientX, ev.clientY) || activePoint;
      if (clicked && !clicked.is_target && onSelectVideo) {
        onSelectVideo(clicked.bvid, clicked.title);
      }
    });
  };

  draw();

  if (typeof ResizeObserver === 'function') {
    let { rawW: lastW, rawH: lastH } = measureBox();
    const regEntry = { ro: null, rafId: 0 };
    const ro = new ResizeObserver(() => {
      if (!container.isConnected) {
        ro.disconnect();
        return;
      }
      if (regEntry.rafId) {
        cancelAnimationFrame(regEntry.rafId);
      }
      regEntry.rafId = requestAnimationFrame(() => {
        regEntry.rafId = 0;
        if (!container.isConnected) {
          ro.disconnect();
          return;
        }
        const next = measureBox();
        if (
          next.rawW > 0 &&
          next.rawH > 0 &&
          (Math.abs(next.rawW - lastW) >= 2 || Math.abs(next.rawH - lastH) >= 2)
        ) {
          lastW = next.rawW;
          lastH = next.rawH;
          draw();
        }
      });
    });
    ro.observe(container);
    regEntry.ro = ro;
    benchmarkRegistry.set(container, regEntry);
  }
}

/**
 * Linearly interpolates a numeric field along an hour-sorted array.
 * @param {Array<Record<string, any>>} arr
 * @param {string} key
 * @param {number} hour
 * @returns {number | null}
 */
function interpHourSeries(arr, key, hour) {
  if (!Array.isArray(arr) || arr.length === 0) return null;
  const pts = arr.filter((p) => p && p[key] != null && Number.isFinite(Number(p[key])));
  if (pts.length === 0) return null;
  if (hour < pts[0].hour || hour > pts[pts.length - 1].hour) return null;
  for (let i = 0; i < pts.length; i += 1) {
    if (Math.abs(pts[i].hour - hour) < 1e-6) return Number(pts[i][key]);
    if (i + 1 < pts.length && pts[i].hour <= hour && hour <= pts[i + 1].hour) {
      const span = pts[i + 1].hour - pts[i].hour;
      const ratio = span > 0 ? (hour - pts[i].hour) / span : 0;
      return Number(pts[i][key]) + (Number(pts[i + 1][key]) - Number(pts[i][key])) * ratio;
    }
  }
  return null;
}

/**
 * Formats an hour tick concisely on the time axis (e.g. 0h, 12h, 24h, 3天).
 * @param {number} h
 * @param {number} horizon
 * @returns {string}
 */
function formatLaunchHourTick(h, horizon) {
  if (h === 0) return '0h';
  if (horizon >= 168 && h >= 24 && h % 24 === 0) {
    return `${h / 24}天`;
  }
  return `${Number(h.toFixed(1))}h`;
}

/**
 * Renders the Fixed-Checkpoint Launch Scatter Plot (X = 6h / 12h / 24h / 48h / 72h, Y = cumulative plays),
 * plotting each recent-90-day peer video as one beeswarm-separated dot per checkpoint column,
 * with peer trajectory highlight on hover, click-to-open peer, and prominent pink diamond markers
 * + connecting line (+ live tip if <72h) for the currently opened video.
 *
 * @param {HTMLElement} container
 * @param {object} payload
 * @param {{ onSelectVideo?: (bvid: string, title: string) => void }} [options]
 */
export function renderLaunchCurveChart(container, payload, options = {}) {
  if (!container) return;
  clearLaunchBenchmarkChart(container);

  const rawCheckpoints = Array.isArray(payload?.checkpoints)
    ? payload.checkpoints.map((h) => Number(h)).filter((h) => Number.isFinite(h) && h > 0)
    : [];
  const checkpoints = rawCheckpoints.length > 0 ? rawCheckpoints : [6, 12, 24, 48, 72];
  const peerSeries = Array.isArray(payload?.peer_series) ? payload.peer_series : [];
  const targetPts = Array.isArray(payload?.target_points) ? payload.target_points : [];
  const targetLive = payload?.target_live_point || null;
  const medians = payload?.checkpoint_medians || {};
  const onSelectVideo = typeof options.onSelectVideo === 'function' ? options.onSelectVideo : null;

  const hasAnyPeerPts = peerSeries.some((p) => Array.isArray(p.points) && p.points.length > 0);
  if (!hasAnyPeerPts && targetPts.length === 0 && !targetLive) {
    container.innerHTML =
      '<div class="chart-empty mono">该账号暂无可对标的新稿 6/12/24/48/72h 起量数据（需发布后持续采集）</div>';
    return;
  }

  const tierColors = {
    target: 'var(--sig-pink)',
    hit: 'var(--sig-emerald)',
    mid: 'var(--sig-amber)',
    low: 'var(--text-muted)',
  };
  const getTierColor = (tier, fallback = tierColors.low) =>
    Object.prototype.hasOwnProperty.call(tierColors, tier) ? tierColors[tier] : fallback;
  const getSafeTierClass = (tier) =>
    Object.prototype.hasOwnProperty.call(tierColors, tier) ? tier : 'low';
  const getMedianAt = (hKey) =>
    Object.prototype.hasOwnProperty.call(medians, hKey) ? medians[hKey] : null;

  const measureCurveBox = () => {
    const rect = container.getBoundingClientRect();
    const rawW = Math.round(container.clientWidth || rect.width || 0);
    const rawH = Math.round(container.clientHeight || rect.height || 0);
    const W = Math.max(280, rawW > 0 ? rawW : 680);
    const fallbackH = W < 480 ? 260 : 320;
    const H = Math.max(220, Math.min(760, rawH >= 180 ? rawH : fallbackH));
    return { W, H, rawW, rawH };
  };

  const draw = () => {
    const { W, H } = measureCurveBox();
    const pad = { l: 58, r: 24, t: 22, b: 44 };
    const cw = Math.max(160, W - pad.l - pad.r);
    const ch = Math.max(110, H - pad.t - pad.b);

    let maxPlayRaw = 1000;
    for (const peer of peerSeries) {
      for (const pt of peer.points || []) {
        const pv = safeNum(pt.play);
        if (pv > maxPlayRaw) maxPlayRaw = pv;
      }
    }
    for (const pt of targetPts) {
      const pv = safeNum(pt.play);
      if (pv > maxPlayRaw) maxPlayRaw = pv;
    }
    if (targetLive) {
      const lv = safeNum(targetLive.play);
      if (lv > maxPlayRaw) maxPlayRaw = lv;
    }

    const yAxis = buildTightAxis(maxPlayRaw, {
      targetTicks: 5,
      headroomRatio: 0.08,
      minHeadroomRatio: Math.max(0.06, 18 / ch),
      maxOvershootRatio: 1.16,
      integerOnly: true,
    });
    const nCols = checkpoints.length;
    const colW = cw / nCols;
    const colCenterX = (idx) => pad.l + (idx + 0.5) * colW;
    const mapY = (v) => pad.t + ch - (safeNum(v) / yAxis.max) * ch;

    const mapHourToX = (h) => {
      const val = safeNum(h);
      const exactIdx = checkpoints.indexOf(val);
      if (exactIdx >= 0) return colCenterX(exactIdx);
      if (val < checkpoints[0]) {
        const ratio = Math.max(0.15, val / Math.max(1, checkpoints[0]));
        return pad.l + ratio * (colCenterX(0) - pad.l);
      }
      for (let i = 0; i < nCols - 1; i += 1) {
        if (val >= checkpoints[i] && val <= checkpoints[i + 1]) {
          const frac = (val - checkpoints[i]) / Math.max(1, checkpoints[i + 1] - checkpoints[i]);
          return colCenterX(i) + frac * (colCenterX(i + 1) - colCenterX(i));
        }
      }
      return colCenterX(nCols - 1);
    };

    // Grid + column vertical guides
    let gridMarkup = '';
    for (const yv of yAxis.ticks) {
      const yy = mapY(yv);
      gridMarkup += `<line x1="${pad.l}" y1="${f2(yy)}" x2="${W - pad.r}" y2="${f2(yy)}" stroke="var(--line-grid)" stroke-width="1" stroke-dasharray="2 3" />`;
      gridMarkup += `<text x="${pad.l - 7}" y="${f2(yy + 3.5)}" text-anchor="end" class="bench-axis-text">${yv === 0 ? '0' : escapeText(formatCompactCount(yv))}</text>`;
    }

    let medianMarkup = '';
    const maxSpread = Math.min(28, Math.max(10, colW * 0.28));
    for (let i = 0; i < nCols; i += 1) {
      const h = checkpoints[i];
      const cx = colCenterX(i);
      gridMarkup += `<line x1="${f2(cx)}" y1="${pad.t}" x2="${f2(cx)}" y2="${H - pad.b}" stroke="var(--line-grid)" stroke-width="1" stroke-opacity="0.75" />`;
      gridMarkup += `<text x="${f2(cx)}" y="${H - pad.b + 16}" text-anchor="middle" class="bench-axis-text" style="font-weight:600;fill:var(--text-secondary)">${h}h</text>`;

      const med = getMedianAt(String(h));
      if (med != null && Number.isFinite(Number(med)) && Number(med) >= 0) {
        const my = mapY(med);
        const halfW = Math.min(26, maxSpread + 4);
        medianMarkup += `
          <line x1="${f2(cx - halfW)}" y1="${f2(my)}" x2="${f2(cx + halfW)}" y2="${f2(my)}" stroke="var(--line-strong)" stroke-width="1.5" stroke-dasharray="3 2" />
        `;
      }
    }

    gridMarkup += `<text x="${f2(pad.l + cw / 2)}" y="${H - 5}" text-anchor="middle" class="bench-axis-title">发布后固定观测时刻</text>`;
    gridMarkup += `<text x="13" y="${f2(pad.t + ch / 2)}" text-anchor="middle" transform="rotate(-90 13 ${f2(pad.t + ch / 2)})" class="bench-axis-title">累计播放量</text>`;

    // Place peer dots per column with gentle beeswarm horizontal spread so zero dots collide
    const allDots = [];
    const peerByBvid = new Map();
    const byCol = new Map(checkpoints.map((h) => [h, []]));

    for (const peer of peerSeries) {
      for (const pt of peer.points || []) {
        const h = Number(pt.hour);
        if (!byCol.has(h)) continue;
        const cleanPlay = safeNum(pt.play);
        byCol.get(h).push({
          is_target: false,
          bvid: peer.bvid,
          title: peer.title,
          pubdate: peer.pubdate,
          duration: peer.duration,
          age_hours: safeNum(peer.age_hours),
          final_play: safeNum(peer.final_play),
          play_count_7d: peer.play_count_7d,
          like_rate: safeNum(peer.like_rate),
          tier: peer.tier,
          hour: h,
          play: cleanPlay,
          online: pt.online != null && Number.isFinite(Number(pt.online)) ? safeNum(pt.online) : null,
          _cx: mapHourToX(h),
          _cy: mapY(cleanPlay),
        });
      }
    }

    const tierOrder = { low: 0, mid: 1, hit: 2 };
    const getTierOrder = (tier) =>
      Object.prototype.hasOwnProperty.call(tierOrder, tier) ? tierOrder[tier] : 0;
    let peerDotsMarkup = '';
    const dotGap = 9.5;

    for (let ci = 0; ci < nCols; ci += 1) {
      const h = checkpoints[ci];
      const baseX = colCenterX(ci);
      const colDots = byCol.get(h) || [];
      colDots.sort((a, b) => a._cy - b._cy);
      const placed = [];

      for (const d of colDots) {
        let bestDx = 0;
        const stepDx = 7.5;
        for (let ring = 0; ring <= 8; ring += 1) {
          const candidates = ring === 0 ? [0] : [-ring * stepDx, ring * stepDx];
          let found = false;
          for (const dx of candidates) {
            if (Math.abs(dx) > maxSpread) continue;
            const tx = baseX + dx;
            const collides = placed.some(
              (p) => Math.hypot(p._cx - tx, p._cy - d._cy) < dotGap
            );
            if (!collides) {
              bestDx = dx;
              found = true;
              break;
            }
          }
          if (found) break;
        }
        d._cx = baseX + bestDx;
        placed.push(d);
      }

      // Draw low -> mid -> hit so hits sit cleanly on top
      placed.sort((a, b) => getTierOrder(a.tier) - getTierOrder(b.tier));
      for (const d of placed) {
        allDots.push(d);
        const col = getTierColor(d.tier);
        if (!peerByBvid.has(d.bvid)) {
          peerByBvid.set(d.bvid, { pts: [], col });
        }
        peerByBvid.get(d.bvid).pts.push(d);
        const r = d.tier === 'hit' ? 4.6 : d.tier === 'mid' ? 4.0 : 3.5;
        const op = d.tier === 'hit' ? '0.9' : d.tier === 'mid' ? '0.84' : '0.6';
        peerDotsMarkup += `<circle class="bench-scatter-pt" cx="${f2(d._cx)}" cy="${f2(d._cy)}" r="${r}" fill="${col}" fill-opacity="${op}" stroke="var(--bg-surface)" stroke-width="0.9" />`;
      }
    }

    for (const entry of peerByBvid.values()) {
      entry.pts.sort((a, b) => a.hour - b.hour);
    }

    // Current video markers at reached fixed checkpoints + optional live tip between checkpoints
    let targetMarkup = '';
    const plottedTarget = [];
    for (const pt of targetPts) {
      const cleanPlay = safeNum(pt.play);
      const cleanHour = safeNum(pt.hour);
      const dot = {
        is_target: true,
        is_live: false,
        bvid: payload.bvid,
        title: payload.target_title || payload.bvid,
        pubdate: payload.target_pubdate,
        duration: payload.target_duration,
        age_hours: safeNum(payload.target_age_hours),
        final_play: safeNum(payload.target_final_play),
        play_count_7d: null,
        like_rate: safeNum(payload.target_like_rate),
        tier: 'target',
        hour: cleanHour,
        play: cleanPlay,
        online: pt.online != null && Number.isFinite(Number(pt.online)) ? safeNum(pt.online) : null,
        _cx: mapHourToX(cleanHour),
        _cy: mapY(cleanPlay),
      };
      plottedTarget.push(dot);
      allDots.push(dot);
    }
    let liveDot = null;
    if (targetLive) {
      const cleanPlay = safeNum(targetLive.play);
      const cleanHour = safeNum(targetLive.hour);
      liveDot = {
        is_target: true,
        is_live: true,
        bvid: payload.bvid,
        title: payload.target_title || payload.bvid,
        pubdate: payload.target_pubdate,
        duration: payload.target_duration,
        age_hours: safeNum(payload.target_age_hours),
        final_play: safeNum(payload.target_final_play),
        play_count_7d: null,
        like_rate: safeNum(payload.target_like_rate),
        tier: 'target',
        hour: cleanHour,
        play: cleanPlay,
        online:
          targetLive.online != null && Number.isFinite(Number(targetLive.online))
            ? safeNum(targetLive.online)
            : null,
        _cx: mapHourToX(cleanHour),
        _cy: mapY(cleanPlay),
      };
      allDots.push(liveDot);
    }

    if (plottedTarget.length >= 2) {
      const tPath = plottedTarget
        .map((p, i) => `${i === 0 ? 'M' : 'L'}${f2(p._cx)},${f2(p._cy)}`)
        .join(' ');
      targetMarkup += `<path d="${tPath}" fill="none" stroke="var(--sig-pink)" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" />`;
    }
    if (liveDot && plottedTarget.length >= 1) {
      const prev = plottedTarget[plottedTarget.length - 1];
      targetMarkup += `<line x1="${f2(prev._cx)}" y1="${f2(prev._cy)}" x2="${f2(liveDot._cx)}" y2="${f2(liveDot._cy)}" stroke="var(--sig-pink)" stroke-width="1.8" stroke-dasharray="4 3" />`;
    }

    for (const p of plottedTarget) {
      const r = 5.4;
      targetMarkup += `<polygon points="${f2(p._cx)},${f2(p._cy - r)} ${f2(p._cx + r)},${f2(p._cy)} ${f2(p._cx)},${f2(p._cy + r)} ${f2(p._cx - r)},${f2(p._cy)}" fill="var(--sig-pink)" stroke="var(--bg-surface)" stroke-width="1.6" />`;
    }

    const tip = liveDot || (plottedTarget.length ? plottedTarget[plottedTarget.length - 1] : null);
    if (tip) {
      const tx = tip._cx;
      const ty = tip._cy;
      const r = 6.4;
      const pillText = tip.is_live
        ? `★ 当前(${tip.hour}h) · ${formatCompactCount(tip.play)}`
        : `★ 当前稿件 (${tip.hour}h · ${formatCompactCount(tip.play)})`;
      const pillPadX = 6;
      const pillW = Math.min(234, pillText.length * 7.2 + pillPadX * 2 + 8);
      const anchor = tx + 16 + pillW <= W - pad.r ? 'start' : 'end';
      const rx = anchor === 'start' ? tx + 14 : Math.max(pad.l + 4, tx - 14 - pillW);
      const ry = Math.max(pad.t + 4, Math.min(H - pad.b - 24, ty - 14));

      targetMarkup += `
        <circle class="bench-target-halo" cx="${f2(tx)}" cy="${f2(ty)}" r="14" fill="var(--sig-pink)" fill-opacity="0.22" />
        <circle cx="${f2(tx)}" cy="${f2(ty)}" r="10" fill="none" stroke="var(--sig-pink)" stroke-width="1.3" stroke-dasharray="3 2" />
        <polygon points="${f2(tx)},${f2(ty - r)} ${f2(tx + r)},${f2(ty)} ${f2(tx)},${f2(ty + r)} ${f2(tx - r)},${f2(ty)}" fill="var(--sig-pink)" stroke="var(--bg-surface)" stroke-width="1.8" />
        <g class="bench-target-pill">
          <rect x="${f2(rx)}" y="${f2(ry)}" width="${f2(pillW)}" height="20" fill="var(--bg-elevated)" stroke="var(--sig-pink)" stroke-width="1.2" />
          <text x="${f2(anchor === 'start' ? rx + pillPadX : rx + pillW - pillPadX)}" y="${f2(ry + 14)}" text-anchor="${anchor}" class="bench-callout-target">${escapeText(pillText)}</text>
        </g>
      `;
    }

    container.innerHTML = `
      <div class="bench-canvas-wrap">
        <svg class="bench-svg" viewBox="0 0 ${W} ${H}" width="100%" height="100%" preserveAspectRatio="xMidYMid meet" role="img" aria-label="发布后 6/12/24/48/72 小时播放量散点图">
          <g class="bench-grid-layer">${gridMarkup}</g>
          <g class="bench-median-layer">${medianMarkup}</g>
          <g class="bench-dots-layer">${peerDotsMarkup}</g>
          <g class="bench-hover-trail-layer"></g>
          <g class="bench-target-layer">${targetMarkup}</g>
          <g class="bench-crosshair-layer" style="display:none">
            <line class="bench-guide-x" x1="${pad.l}" y1="0" x2="${W - pad.r}" y2="0" stroke="var(--line-strong)" stroke-width="1" stroke-dasharray="2 2" />
            <circle class="bench-focus-ring" cx="0" cy="0" r="8.5" fill="none" stroke="var(--sig-cyan)" stroke-width="1.6" />
          </g>
        </svg>
        <div class="bench-hud hidden" aria-hidden="true"></div>
      </div>
    `;

    const svg = container.querySelector('svg.bench-svg');
    const hoverTrail = container.querySelector('.bench-hover-trail-layer');
    const crosshair = container.querySelector('.bench-crosshair-layer');
    const guideX = container.querySelector('.bench-guide-x');
    const focusRing = container.querySelector('.bench-focus-ring');
    const hud = container.querySelector('.bench-hud');
    if (!svg || !hud || !crosshair || !hoverTrail) return;

    let activeDot = null;

    const findNearest = (clientX, clientY) => {
      const sRect = svg.getBoundingClientRect();
      const px = ((clientX - sRect.left) / Math.max(1, sRect.width)) * W;
      const py = ((clientY - sRect.top) / Math.max(1, sRect.height)) * H;
      let best = null;
      let bestD = 22;
      for (const d of allDots) {
        const dist = Math.hypot(d._cx - px, d._cy - py) - (d.is_target ? 2.5 : 0);
        if (dist < bestD) {
          bestD = dist;
          best = d;
        }
      }
      return best;
    };

    const showDot = (dot) => {
      activeDot = dot;
      const col = getTierColor(dot.tier);

      if (!dot.is_target && peerByBvid.has(dot.bvid)) {
        const entry = peerByBvid.get(dot.bvid);
        const pathD = entry.pts
          .map((p, i) => `${i === 0 ? 'M' : 'L'}${f2(p._cx)},${f2(p._cy)}`)
          .join(' ');
        const ptsSvg = entry.pts
          .map(
            (p) =>
              `<circle cx="${f2(p._cx)}" cy="${f2(p._cy)}" r="4.8" fill="${entry.col}" stroke="var(--bg-surface)" stroke-width="1.4" />`
          )
          .join('');
        hoverTrail.innerHTML = `
          ${entry.pts.length >= 2 ? `<path d="${pathD}" fill="none" stroke="${entry.col}" stroke-width="2" stroke-opacity="0.9" />` : ''}
          ${ptsSvg}
        `;
      } else {
        hoverTrail.innerHTML = '';
      }

      crosshair.style.display = '';
      guideX.setAttribute('y1', f2(dot._cy));
      guideX.setAttribute('y2', f2(dot._cy));
      focusRing.setAttribute('cx', f2(dot._cx));
      focusRing.setAttribute('cy', f2(dot._cy));
      focusRing.setAttribute('stroke', col);

      const tierLabelMap = {
        target: dot.is_live ? `★ 当前实时 (${dot.hour}h)` : `★ 当前稿件 (${dot.hour}h)`,
        hit: '爆款档',
        mid: '中热档',
        low: '平淡档',
      };
      const tierLabel = Object.prototype.hasOwnProperty.call(tierLabelMap, dot.tier)
        ? tierLabelMap[dot.tier]
        : '';
      const finalLabel = dot.play_count_7d != null && dot.age_hours >= 168 ? '7日播放' : '累计总播';
      const medAtH = getMedianAt(String(dot.hour));
      let diffHtml = '';
      if (medAtH != null && Number.isFinite(Number(medAtH)) && Number(medAtH) > 0) {
        const pct = Math.round(((dot.play - Number(medAtH)) / Number(medAtH)) * 100);
        diffHtml = `<span>较同节点中位</span><strong>${pct >= 0 ? '+' : ''}${pct}%</strong>`;
      }

      hud.innerHTML = `
        <div class="bench-hud-head">
          <span class="bench-hud-badge is-${escapeText(getSafeTierClass(dot.tier))} mono">${escapeText(tierLabel)}</span>
          <span class="bench-hud-meta mono">${escapeText(formatPubdateShort(dot.pubdate))} · ${escapeText(formatDurationShort(dot.duration))}</span>
        </div>
        <div class="bench-hud-title">${escapeText(dot.title)}</div>
        <div class="bench-hud-grid mono">
          <span>${dot.hour}h 播放量</span><strong>${safeNum(dot.play).toLocaleString('zh-CN')}</strong>
          ${diffHtml}
          ${dot.online != null ? `<span>当时在看</span><strong>${safeNum(dot.online).toLocaleString('zh-CN')} 人</strong>` : ''}
          <span>${escapeText(finalLabel)}</span><strong>${safeNum(dot.final_play).toLocaleString('zh-CN')}</strong>
          <span>点赞率</span><strong>${safeNum(dot.like_rate).toFixed(1)}%</strong>
        </div>
        ${!dot.is_target && onSelectVideo ? '<div class="bench-hud-hint mono">点击切换到该视频趋势 ↗</div>' : ''}
      `;
      hud.classList.remove('hidden');

      const sRect = svg.getBoundingClientRect();
      const scaleX = sRect.width / W;
      const scaleY = sRect.height / H;
      const dotX = dot._cx * scaleX;
      const dotY = dot._cy * scaleY;
      const hudW = hud.offsetWidth || 244;
      const hudH = hud.offsetHeight || 152;
      const left =
        dotX + 14 + hudW <= sRect.width - 6
          ? dotX + 14
          : Math.max(6, dotX - hudW - 14);
      const top = Math.max(6, Math.min(sRect.height - hudH - 6, dotY - hudH * 0.45));
      hud.style.transform = `translate3d(${Math.round(left)}px, ${Math.round(top)}px, 0)`;
      svg.style.cursor = !dot.is_target && onSelectVideo ? 'pointer' : 'crosshair';
    };

    const hideDot = () => {
      activeDot = null;
      hoverTrail.innerHTML = '';
      crosshair.style.display = 'none';
      hud.classList.add('hidden');
      svg.style.cursor = 'default';
    };

    svg.addEventListener('pointermove', (ev) => {
      const nearest = findNearest(ev.clientX, ev.clientY);
      if (nearest) {
        showDot(nearest);
      } else {
        hideDot();
      }
    });
    svg.addEventListener('pointerleave', hideDot);
    svg.addEventListener('click', (ev) => {
      const clicked = findNearest(ev.clientX, ev.clientY) || activeDot;
      if (clicked && !clicked.is_target && onSelectVideo) {
        onSelectVideo(clicked.bvid, clicked.title);
      }
    });
  };

  draw();

  if (typeof ResizeObserver === 'function') {
    let { rawW: lastW, rawH: lastH } = measureCurveBox();
    const regEntry = { ro: null, rafId: 0 };
    const ro = new ResizeObserver(() => {
      if (!container.isConnected) {
        ro.disconnect();
        return;
      }
      if (regEntry.rafId) {
        cancelAnimationFrame(regEntry.rafId);
      }
      regEntry.rafId = requestAnimationFrame(() => {
        regEntry.rafId = 0;
        if (!container.isConnected) {
          ro.disconnect();
          return;
        }
        const next = measureCurveBox();
        if (
          next.rawW > 0 &&
          next.rawH > 0 &&
          (Math.abs(next.rawW - lastW) >= 2 || Math.abs(next.rawH - lastH) >= 2)
        ) {
          lastW = next.rawW;
          lastH = next.rawH;
          draw();
        }
      });
    });
    ro.observe(container);
    regEntry.ro = ro;
    benchmarkRegistry.set(container, regEntry);
  }
}
