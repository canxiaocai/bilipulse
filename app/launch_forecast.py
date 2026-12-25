"""Calibrated stage-aware 72h play & hit-probability forecast engine (pure Python stdlib).

Implements the Cand_C_Hybrid model calibrated on BiliPulse's empirical launch dataset:
- Log-growth target transform u = log((p72 - play_h) / play_h + c0) with c0 = 0.015
- 8 dimensionless BJT diurnal-adjusted launch features
- log(h)-interpolated anchor prior tables across [0.5h .. 48h] with smooth taper to 72h
- 2-iteration IRLS Huber-Ridge account adaptation shrunk toward empirical-Bayes prior
- Importance-weighted Gaussian residual kNN + smoothed empirical-prior mixture CDF
- 32-step bisection for P25 / P50 / P75 quantiles and exact hit probability
"""

from __future__ import annotations

import datetime
import math
import statistics
from typing import Any, Optional

MODEL_VERSION = "cand_c_hybrid_v1"

BJT_TZ = datetime.timezone(datetime.timedelta(hours=8))
_SQRT2 = math.sqrt(2.0)

# Calibrated model hyperparameters (matching cv_model.py Cand_C_Hybrid)
GROWTH_C0 = 0.015
HUBER_K = 1.35
LAMBDA_ACC_SLOPE = 25.0
SD_CAL_SCALE = 1.06
SIGMA_KNN = 2.4
KAPPA_Q = 6.0

ANCHOR_HOURS: tuple[float, ...] = (0.5, 1.0, 2.0, 3.0, 4.0, 6.0, 12.0, 24.0, 48.0)

# Calibrated 24-hour BJT relative traffic curve (hour 0..23, mean = 1.0)
DIURNAL_BJT_24H: tuple[float, ...] = (
    1.2395, 0.9593, 0.6647, 0.4383, 0.3301, 0.3131,
    0.4165, 0.6114, 0.8273, 0.9905, 1.1191, 1.3581,
    1.5128, 1.2253, 1.0672, 1.0273, 1.1114, 1.2306,
    1.2771, 1.2394, 1.1499, 1.2016, 1.3153, 1.3742,
)

# Calibrated anchor knot priors fit on n=188 clean 72h videos across 12 accounts.
# Feature order (indices 1..8 after intercept 0):
#   1: f_vel_g   (velocity-projected remaining log-growth)
#   2: f_onl_g   (online-implied remaining log-growth)
#   3: f_onl_hld (online retention vs peak so far)
#   4: f_diurnal (pure BJT diurnal timing offset)
#   5: f_lr      (cumulative like-rate quality)
#   6: f_mlr     (1-4h marginal like-rate retention)
#   7: f_onl_brk (post-1h online breakout vs 1h peak)
#   8: f_vel_mom (current diurnal-adj vel vs cumulative avg vel)
_RAW_ANCHOR_KNOTS: dict[float, dict[str, Any]] = {
    0.5: {
        "means": [4.5987, 2.2276, -0.4048, -0.099, -0.4484, 0.0, 0.0, -0.1946],
        "stds": [0.3734, 1.8725, 0.3678, 0.2673, 1.1447, 1.0, 1.0, 0.2695],
        "w_global": [3.154, 0.1347, -0.1168, 0.0187, 0.0673, 0.4654, 0.0, 0.0, 0.1275],
        "w_within": [3.154, 0.1304, 0.3272, -0.1545, 0.0967, 0.1026, 0.0, 0.0, 0.0962],
        "sd_total": 0.9262,
        "sd_within": 0.705,
        "kappa_eb": 1.0,
    },
    1.0: {
        "means": [3.7956, 1.6493, -0.6008, -0.0977, -0.4734, 0.0, 0.0, -0.2978],
        "stds": [0.3826, 1.7728, 0.399, 0.2821, 1.1866, 1.0, 1.0, 0.2329],
        "w_global": [2.6814, 0.1017, -0.1399, 0.1381, 0.1064, 0.5121, 0.0, 0.0, 0.0442],
        "w_within": [2.6814, 0.1106, 0.3112, -0.0112, 0.1219, 0.1234, 0.0, 0.0, 0.0264],
        "sd_total": 0.9364,
        "sd_within": 0.7561,
        "kappa_eb": 1.0,
    },
    2.0: {
        "means": [3.1269, 1.1805, -0.7069, -0.0908, -0.5257, -0.0226, -0.3723, -0.2675],
        "stds": [0.3946, 1.7499, 0.46, 0.2886, 1.25, 0.2015, 0.3979, 0.2782],
        "w_global": [2.0964, 0.1689, -0.0749, 0.2247, 0.1038, 0.4794, -0.0498, -0.1113, 0.1375],
        "w_within": [2.0964, 0.1135, 0.326, 0.2025, 0.1241, -0.045, 0.0621, -0.2123, 0.0317],
        "sd_total": 0.8187,
        "sd_within": 0.666,
        "kappa_eb": 1.0,
    },
    3.0: {
        "means": [2.6463, 0.9831, -0.8147, -0.0768, -0.5532, -0.0528, -0.5438, -0.3362],
        "stds": [0.4539, 1.5831, 0.501, 0.2982, 1.2872, 0.4685, 0.6211, 0.3395],
        "w_global": [1.7508, 0.2333, -0.1058, 0.2493, 0.1125, 0.4922, -0.0049, -0.2969, 0.2017],
        "w_within": [1.7508, 0.1725, 0.2115, 0.2174, 0.1579, -0.0079, 0.0324, -0.2717, 0.0751],
        "sd_total": 0.8631,
        "sd_within": 0.7088,
        "kappa_eb": 1.0091,
    },
    4.0: {
        "means": [2.4104, 0.718, -0.962, -0.0558, -0.5546, -0.0444, -0.5461, -0.2917],
        "stds": [0.5282, 1.6717, 0.5862, 0.3078, 1.3325, 0.487, 0.6641, 0.4165],
        "w_global": [1.466, 0.1985, -0.0902, 0.1258, 0.0735, 0.4774, 0.0415, -0.031, 0.1937],
        "w_within": [1.466, 0.1862, 0.2765, 0.1424, 0.1512, 0.0262, 0.0682, -0.2056, 0.0975],
        "sd_total": 0.8229,
        "sd_within": 0.6577,
        "kappa_eb": 1.0,
    },
    6.0: {
        "means": [1.9292, 0.366, -1.2184, 0.0024, -0.5573, -0.0444, -0.6044, -0.3661],
        "stds": [0.7721, 1.5853, 0.758, 0.3118, 1.3693, 0.487, 0.8263, 0.5917],
        "w_global": [1.0864, -0.0056, -0.117, 0.1762, 0.1509, 0.3779, -0.0568, 0.2218, 0.2305],
        "w_within": [1.0864, 0.0923, 0.3227, 0.0621, 0.2208, -0.0485, 0.0302, -0.0457, 0.1958],
        "sd_total": 0.7521,
        "sd_within": 0.6005,
        "kappa_eb": 1.0,
    },
    12.0: {
        "means": [1.0545, -0.5513, -1.4442, 0.074, -0.5953, -0.0444, -0.9595, -0.5234],
        "stds": [0.7086, 1.554, 0.8696, 0.2097, 1.4108, 0.487, 1.1129, 0.6387],
        "w_global": [0.3994, 0.1763, -0.1212, 0.061, 0.2213, 0.4609, -0.0826, 0.199, 0.1448],
        "w_within": [0.3994, 0.1872, 0.1839, 0.0492, 0.1864, 0.0097, -0.0661, -0.0272, 0.1237],
        "sd_total": 0.63,
        "sd_within": 0.4965,
        "kappa_eb": 1.0,
    },
    24.0: {
        "means": [-0.1799, -1.4705, -1.7817, 0.0, -0.3245, -0.0148, -1.2701, -0.7446],
        "stds": [0.8673, 1.288, 0.894, 1.0, 0.7037, 0.1623, 1.2949, 0.7803],
        "w_global": [-0.6809, 0.195, 0.0386, 0.1188, 0.0, 0.3426, -0.0334, -0.0319, 0.1842],
        "w_within": [-0.6809, 0.1223, 0.2008, 0.0769, 0.0, 0.0465, -0.0117, -0.0825, 0.1059],
        "sd_total": 0.4604,
        "sd_within": 0.4356,
        "kappa_eb": 1.2106,
    },
    48.0: {
        "means": [-1.9088, -3.029, -2.548, 0.0, 0.0, 0.0, 0.0, -1.1332],
        "stds": [0.7804, 0.9171, 0.8301, 1.0, 1.0, 1.0, 1.0, 0.7312],
        "w_global": [-2.0687, 0.2256, -0.0688, 0.1617, 0.0, 0.0, 0.0, 0.0, 0.2142],
        "w_within": [-2.0687, 0.148, 0.0547, 0.0975, 0.0, 0.0, 0.0, 0.0, 0.138],
        "sd_total": 0.4372,
        "sd_within": 0.4016,
        "kappa_eb": 1.7331,
    },
}

ANCHOR_PRIORS: dict[float, dict[str, Any]] = {
    h: {
        "means": [0.0, *k["means"]],
        "stds": [1.0, *k["stds"]],
        "w_global": list(k["w_global"]),
        "w_within": list(k["w_within"]),
        "sd_total": float(k["sd_total"]),
        "sd_within": float(k["sd_within"]),
        "kappa_eb": float(k["kappa_eb"]),
        "p": len(k["w_global"]),
    }
    for h, k in _RAW_ANCHOR_KNOTS.items()
}

_CONFIDENCE_LABELS: dict[str, str] = {
    "very_high": "极高置信",
    "high": "较高置信",
    "medium": "中等置信",
    "low": "早期参考",
}


class _DiurnalCurve:
    """O(1) piecewise-constant/linear BJT diurnal traffic integrator."""

    __slots__ = ("df", "pref", "day_sum")

    def __init__(self, df: tuple[float, ...]) -> None:
        self.df = df
        pref = [0.0] * 25
        for h in range(24):
            pref[h + 1] = pref[h] + df[h]
        self.pref = pref
        self.day_sum = pref[24]

    def _cum(self, t: float) -> float:
        days = math.floor(t / 24.0)
        rem = t - days * 24.0
        h = int(rem)
        frac = rem - h
        return days * self.day_sum + self.pref[h] + frac * self.df[h % 24]

    def integral(self, pub_h: float, h0: float, h1: float) -> float:
        if h1 <= h0:
            return 0.0
        return self._cum(pub_h + h1) - self._cum(pub_h + h0)

    def at(self, bjt_h: float) -> float:
        x = bjt_h % 24.0
        h0 = int(x)
        frac = x - h0
        return self.df[h0] * (1.0 - frac) + self.df[(h0 + 1) % 24] * frac


_DIURNAL = _DiurnalCurve(DIURNAL_BJT_24H)


def _clamp(val: float, lo: float, hi: float) -> float:
    return lo if val < lo else (hi if val > hi else val)


def _norm_cdf(z: float) -> float:
    return 0.5 * (1.0 + math.erf(z / _SQRT2))


def velocity_window(h: float) -> float:
    """Empirical velocity measurement window (hours) matching calibrated model."""
    if h <= 1.5:
        return max(0.25, 0.5 * h)
    if h <= 6.0:
        return 1.0
    if h <= 24.0:
        return 2.0
    return 4.0


def _u_from_play(p72: float, ph: float) -> float:
    return math.log(max(0.0, (p72 - ph) / max(1.0, ph)) + GROWTH_C0)


def _play_from_u(ph: float, u: float) -> float:
    return ph * (1.0 + max(0.0, math.exp(_clamp(u, -10.0, 9.0)) - GROWTH_C0))


def _robust_sd(vals: list[float], fallback: float = 0.5) -> float:
    n = len(vals)
    if n < 2:
        return fallback
    med = statistics.median(vals)
    mad = statistics.median(abs(v - med) for v in vals)
    sd_mad = 1.4826 * mad
    sd_rms = math.sqrt(sum((v - med) ** 2 for v in vals) / max(1, n - 1))
    return max(0.05, 0.65 * sd_mad + 0.35 * sd_rms)


def _solve_linear_system(A: list[list[float]], b: list[float]) -> list[float]:
    n = len(b)
    M = [row[:] + [b[i]] for i, row in enumerate(A)]
    for col in range(n):
        piv = max(range(col, n), key=lambda r: abs(M[r][col]))
        if abs(M[piv][col]) < 1e-12:
            M[col][col] += 1e-9
            piv = col
        if piv != col:
            M[col], M[piv] = M[piv], M[col]
        diag = M[col][col]
        for j in range(col, n + 1):
            M[col][j] /= diag
        for r in range(n):
            if r != col:
                factor = M[r][col]
                if factor != 0.0:
                    for j in range(col, n + 1):
                        M[r][j] -= factor * M[col][j]
    return [M[i][n] for i in range(n)]


def _fit_ridge_weighted(
    X: list[list[float]],
    y: list[float],
    lambdas: list[float],
    prior_w: Optional[list[float]] = None,
    sample_w: Optional[list[float]] = None,
) -> list[float]:
    p = len(X[0])
    A = [[0.0] * p for _ in range(p)]
    b = [0.0] * p
    for idx, x in enumerate(X):
        sw = 1.0 if sample_w is None else sample_w[idx]
        yi = y[idx]
        for j in range(p):
            xj_sw = x[j] * sw
            b[j] += xj_sw * yi
            for k in range(j, p):
                A[j][k] += xj_sw * x[k]
    for j in range(p):
        for k in range(j):
            A[j][k] = A[k][j]
        A[j][j] += lambdas[j]
        if prior_w is not None:
            b[j] += lambdas[j] * prior_w[j]
    return _solve_linear_system(A, b)


def _fit_huber_ridge(
    X: list[list[float]],
    y: list[float],
    lambdas: list[float],
    prior_w: Optional[list[float]] = None,
    delta: float = 0.8,
    iters: int = 2,
) -> list[float]:
    w = _fit_ridge_weighted(X, y, lambdas, prior_w=prior_w)
    d = max(0.05, delta)
    for _ in range(iters):
        rw = []
        for i, x in enumerate(X):
            r = abs(y[i] - sum(w[j] * x[j] for j in range(len(w))))
            rw.append(1.0 if r <= d else (d / r))
        w = _fit_ridge_weighted(X, y, lambdas, prior_w=prior_w, sample_w=rw)
    return w


def _mixture_cdf(
    x: float,
    prior_mean: float,
    prior_sd: float,
    emp_centers: list[float],
    emp_weights: list[float],
    emp_sd: float,
    gamma: float,
) -> float:
    p_prior = _norm_cdf((x - prior_mean) / max(1e-4, prior_sd))
    if gamma <= 0.0 or not emp_centers:
        return p_prior
    w_sum = sum(emp_weights)
    if w_sum <= 0.0:
        return p_prior
    s = max(1e-4, emp_sd)
    p_emp = sum(w * _norm_cdf((x - c) / s) for c, w in zip(emp_centers, emp_weights)) / w_sum
    return (1.0 - gamma) * p_prior + gamma * p_emp


def _invert_mixture_cdf(
    q: float,
    prior_mean: float,
    prior_sd: float,
    emp_centers: list[float],
    emp_weights: list[float],
    emp_sd: float,
    gamma: float,
) -> float:
    lo = min([prior_mean - 4.5 * prior_sd] + [c - 3.5 * emp_sd for c in emp_centers])
    hi = max([prior_mean + 4.5 * prior_sd] + [c + 3.5 * emp_sd for c in emp_centers])
    for _ in range(32):
        mid = 0.5 * (lo + hi)
        if _mixture_cdf(mid, prior_mean, prior_sd, emp_centers, emp_weights, emp_sd, gamma) < q:
            lo = mid
        else:
            hi = mid
    return 0.5 * (lo + hi)


def _interpolate_prior(h: float) -> dict[str, Any]:
    """Smoothly interpolate global anchor priors in log(h) for any h in [0.5, 72.0)."""
    if h <= ANCHOR_HOURS[0]:
        return ANCHOR_PRIORS[ANCHOR_HOURS[0]]
    if h >= ANCHOR_HOURS[-1]:
        p_last = ANCHOR_PRIORS[ANCHOR_HOURS[-1]]
        if h <= ANCHOR_HOURS[-1]:
            return p_last
        rem_frac = _clamp((72.0 - h) / (72.0 - ANCHOR_HOURS[-1]), 0.0, 1.0)
        out = dict(p_last)
        w_g = list(p_last["w_global"])
        w_w = list(p_last["w_within"])
        g48 = max(0.0, math.exp(w_g[0]) - GROWTH_C0)
        u_adj = math.log(g48 * rem_frac + GROWTH_C0)
        w_g[0] = u_adj
        w_w[0] = u_adj
        out["w_global"] = w_g
        out["w_within"] = w_w
        out["sd_total"] = max(0.05, p_last["sd_total"] * (0.35 + 0.65 * rem_frac))
        out["sd_within"] = max(0.05, p_last["sd_within"] * (0.35 + 0.65 * rem_frac))
        return out

    lo = ANCHOR_HOURS[0]
    hi = ANCHOR_HOURS[-1]
    for k in ANCHOR_HOURS:
        if k <= h:
            lo = k
        if k >= h:
            hi = k
            break
    if lo == hi:
        return ANCHOR_PRIORS[lo]

    t = (math.log(h) - math.log(lo)) / (math.log(hi) - math.log(lo))
    a, b = ANCHOR_PRIORS[lo], ANCHOR_PRIORS[hi]

    def _lerp_list(la: list[float], lb: list[float]) -> list[float]:
        return [la[i] * (1.0 - t) + lb[i] * t for i in range(len(la))]

    return {
        "means": _lerp_list(a["means"], b["means"]),
        "stds": _lerp_list(a["stds"], b["stds"]),
        "w_global": _lerp_list(a["w_global"], b["w_global"]),
        "w_within": _lerp_list(a["w_within"], b["w_within"]),
        "sd_total": a["sd_total"] * (1.0 - t) + b["sd_total"] * t,
        "sd_within": a["sd_within"] * (1.0 - t) + b["sd_within"] * t,
        "kappa_eb": a["kappa_eb"] * (1.0 - t) + b["kappa_eb"] * t,
        "p": a["p"],
    }


def _resolve_pub_hour(feat: dict[str, Any]) -> float:
    raw_ph = feat.get("pub_hour")
    if raw_ph is not None:
        return float(raw_ph) % 24.0
    pubdate = feat.get("pubdate")
    if pubdate is not None and int(pubdate) > 0:
        dt = datetime.datetime.fromtimestamp(int(pubdate), BJT_TZ)
        return dt.hour + dt.minute / 60.0 + dt.second / 3600.0
    return 12.0


def _build_features(feat: dict[str, Any], h: float) -> tuple[list[float], dict[str, Any]]:
    """Build the 9-element feature vector [1.0, f1..f8] and normalized diagnostics."""
    win = velocity_window(h)
    raw_play = max(0.0, float(feat.get("play_h") or 0.0))
    ph = max(10.0, raw_play)
    pub_h = _resolve_pub_hour(feat)

    max_onl_raw = feat.get("max_online_h")
    cur_onl_raw = feat.get("cur_online_h")
    if max_onl_raw is None:
        max_onl_h = max(0.0, float(cur_onl_raw or 0.0))
    else:
        max_onl_h = max(0.0, float(max_onl_raw))
    if cur_onl_raw is None:
        cur_onl_h = max_onl_h * 0.6
    else:
        cur_onl_h = max(0.0, float(cur_onl_raw))

    vel_in = feat.get("recent_vel_h")
    if vel_in is None:
        vel_in = feat.get("vel_raw")
    vel_raw = max(0.0, float(vel_in)) if vel_in is not None else (raw_play / max(0.5, h))

    like_raw = feat.get("like_h")
    like_h = max(0.0, float(like_raw)) if like_raw is not None else None

    mlr_raw = feat.get("mlr_1_4h_retention")
    if mlr_raw is None:
        mlr_raw = feat.get("mlr_ret")
    mlr_ret = max(0.0, float(mlr_raw)) if mlr_raw is not None else None

    max_onl_1h_raw = feat.get("max_online_1h")
    max_onl_1h = max(0.0, float(max_onl_1h_raw)) if max_onl_1h_raw is not None else None

    play_1h_raw = feat.get("play_1h")
    play_1h = max(0.0, float(play_1h_raw)) if play_1h_raw is not None else None

    d_win = max(0.25, _DIURNAL.integral(pub_h, max(0.0, h - win), h) / win)
    d_cur = max(0.25, _DIURNAL.at(pub_h + h))
    d_elap = max(0.2, _DIURNAL.integral(pub_h, 0.0, h))
    d_rem = max(0.0, _DIURNAL.integral(pub_h, h, 72.0))

    vel_adj = vel_raw / d_win
    cur_onl_adj = cur_onl_h / d_cur
    avg_vel_adj = ph / d_elap

    # 1. Velocity-projected remaining log-growth
    f_vel_g = math.log(_clamp((vel_adj * d_rem) / ph, 0.0, 250.0) + GROWTH_C0)
    # 2. Online-implied remaining log-growth (Little's law proxy)
    f_onl_g = math.log(_clamp((cur_onl_adj * 8.0 * d_rem) / ph, 0.0, 250.0) + GROWTH_C0)
    # 3. Online retention vs peak so far
    f_onl_hld = math.log(_clamp((cur_onl_h + 1.0) / (max_onl_h + 1.0), 0.03, 1.0))
    # 4. Pure BJT diurnal timing offset
    naive_ratio = max(1e-3, (72.0 - h) / max(0.25, h))
    eff_ratio = max(1e-3, d_rem / d_elap)
    f_diurnal = _clamp(math.log(eff_ratio / naive_ratio), -1.5, 1.5)
    # 5. Cumulative like-rate quality (damped smoothly after 12h->36h)
    late_damp = _clamp((36.0 - h) / 24.0, 0.0, 1.0)
    has_like = like_h is not None and raw_play >= 20.0 and late_damp > 0.0
    if has_like and like_h is not None:
        lr = _clamp(like_h / ph, 0.005, 0.40)
        f_lr = late_damp * math.log(lr / 0.055)
    else:
        f_lr = 0.0
    # 6. Marginal like-rate retention mlr(1..min(h,4)) / mlr(0..1h)
    ramp_mlr = _clamp((h - 1.2) / 1.8, 0.0, 1.0) * _clamp((30.0 - h) / 18.0, 0.0, 1.0)
    has_mlr = mlr_ret is not None and ramp_mlr > 0.0
    if has_mlr and mlr_ret is not None:
        f_mlr = ramp_mlr * math.log(_clamp(mlr_ret, 0.15, 2.5) / 0.85)
    else:
        f_mlr = 0.0
    # 7. Post-1h online breakout vs 1h fan peak
    ramp_1h = _clamp((h - 1.0) / 1.5, 0.0, 1.0) * _clamp((48.0 - h) / 24.0, 0.0, 1.0)
    has_onl_brk = ramp_1h > 0.0 and max_onl_1h is not None
    if has_onl_brk and max_onl_1h is not None:
        d_1h = max(0.25, _DIURNAL.integral(pub_h, 0.0, 1.0))
        onl1_adj = max_onl_1h / d_1h
        f_onl_brk = ramp_1h * math.log(_clamp((cur_onl_adj + 1.0) / (onl1_adj + 1.0), 0.05, 20.0))
    else:
        f_onl_brk = 0.0
    # 8. Velocity momentum ratio (current diurnal-adj vel vs cumulative avg vel)
    f_vel_mom = math.log(_clamp((vel_adj + 0.05 * avg_vel_adj) / max(1.0, avg_vel_adj), 0.05, 15.0))

    vec = [1.0, f_vel_g, f_onl_g, f_onl_hld, f_diurnal, f_lr, f_mlr, f_onl_brk, f_vel_mom]
    diag = {
        "raw_play": raw_play,
        "vel_raw": vel_raw,
        "cur_onl_h": cur_onl_h,
        "cur_onl_known": cur_onl_raw is not None,
        "max_onl_h": max_onl_h,
        "like_h": like_h,
        "has_like": has_like,
        "mlr_ret": mlr_ret,
        "has_mlr": has_mlr,
        "max_onl_1h": max_onl_1h,
        "has_onl_brk": has_onl_brk,
        "play_1h": play_1h,
        "f_diurnal": f_diurnal,
    }
    return vec, diag


def _standardize(x: list[float], prior: dict[str, Any]) -> list[float]:
    return [1.0] + [(x[j] - prior["means"][j]) / prior["stds"][j] for j in range(1, prior["p"])]


def _compute_confidence(
    h: float,
    p25: float,
    p50: float,
    p75: float,
    n_peers: int,
    target_age_hours: float,
) -> tuple[int, str, str]:
    iqr_log = math.log(max(1.001, p75 / max(1.0, p25)))
    base = 100.0 * math.exp(-0.92 * iqr_log)
    peer_pen = 10.0 * (1.0 - n_peers / (n_peers + 5.0))
    score = int(round(_clamp(base - peer_pen, 15.0, 98.0)))
    if target_age_hours < 0.5:
        score = min(score, 30)
        return score, "low", _CONFIDENCE_LABELS["low"]
    if score >= 85:
        lvl = "very_high"
    elif score >= 68:
        lvl = "high"
    elif score >= 45:
        lvl = "medium"
    else:
        lvl = "low"
    return score, lvl, _CONFIDENCE_LABELS[lvl]


def _direction_from_impact(impact: float) -> str:
    if impact >= 0.04:
        return "up"
    if impact <= -0.04:
        return "down"
    return "neutral"


def _build_signals(
    h: float,
    diag: dict[str, Any],
    zt: list[float],
    z_ref: list[float],
    w_eff: list[float],
) -> list[dict[str, Any]]:
    """Build top 2-4 interpretable telemetry driver signals from feature contributions."""
    contribs = [w_eff[j] * (zt[j] - z_ref[j]) for j in range(len(w_eff))]
    candidates: list[dict[str, Any]] = []

    # 1. Velocity & momentum (indices 1 & 8)
    vel_imp = contribs[1] + contribs[8]
    vel_raw = diag["vel_raw"]
    if vel_raw >= 10000:
        vel_str = f"{vel_raw / 10000.0:.1f}万/h"
    else:
        vel_str = f"{int(round(vel_raw))}/h"
    if h >= 1.1 and diag["play_1h"] is not None and diag["play_1h"] >= 10:
        ret_pct = int(round(vel_raw * 100.0 / diag["play_1h"]))
        vel_detail = f"{vel_str}（首小时 {ret_pct}%）"
    else:
        vel_detail = vel_str
    candidates.append(
        {
            "key": "velocity",
            "label": "近期增速",
            "detail": vel_detail,
            "direction": _direction_from_impact(vel_imp),
            "impact": round(vel_imp, 3),
        }
    )

    # 2. Online level, peak retention & post-1h breakout (indices 2, 3 & 7)
    # Kept in one combined attribution group because all three terms share cur_onl
    # and exhibit collinearity (w[7] is negative in 2-6h anchors); splitting index 7
    # out would invert the sign of "在线反超" (e.g. 0.00x showing an up-arrow).
    onl_imp = contribs[2] + contribs[3] + contribs[7]
    cur_onl = int(round(diag["cur_onl_h"]))
    max_onl = int(round(diag["max_onl_h"]))
    if diag["cur_onl_known"] and max_onl > 0:
        if (
            h >= 1.1
            and diag["has_onl_brk"]
            and diag["max_onl_1h"] is not None
            and diag["max_onl_1h"] >= 1.0
            and diag["cur_onl_h"] >= diag["max_onl_1h"]
        ):
            ratio = diag["cur_onl_h"] / diag["max_onl_1h"]
            onl_detail = f"当前 {cur_onl}（{ratio:.2f}× 首小时）"
        else:
            hold_pct = min(100, int(round(cur_onl * 100.0 / max_onl)))
            onl_detail = f"当前 {cur_onl}（峰值留存 {hold_pct}%）"
    else:
        onl_detail = f"峰值 {max_onl} 在线"
    candidates.append(
        {
            "key": "online",
            "label": "实时在线",
            "detail": onl_detail,
            "direction": _direction_from_impact(onl_imp),
            "impact": round(onl_imp, 3),
        }
    )

    # 3. Cumulative like-rate quality (index 5) — strictly suppressed when likes unavailable
    if diag["has_like"] and diag["like_h"] is not None and diag["raw_play"] >= 20.0:
        lr_imp = contribs[5]
        lr_pct = min(100.0, diag["like_h"] * 100.0 / diag["raw_play"])
        candidates.append(
            {
                "key": "like_rate",
                "label": "点赞承接",
                "detail": f"{lr_pct:.1f}%",
                "direction": _direction_from_impact(lr_imp),
                "impact": round(lr_imp, 3),
            }
        )

    # 4. 1-4h marginal like-rate retention (index 6) — suppressed when unavailable
    if h >= 1.25 and diag["has_mlr"] and diag["mlr_ret"] is not None:
        mlr_imp = contribs[6]
        mlr_pct = int(round(diag["mlr_ret"] * 100.0))
        candidates.append(
            {
                "key": "mlr_retention",
                "label": "1–4h点赞保持",
                "detail": f"{mlr_pct}%",
                "direction": _direction_from_impact(mlr_imp),
                "impact": round(mlr_imp, 3),
            }
        )

    # 5. BJT diurnal timing window (index 4)
    if h < 24.0 and abs(diag["f_diurnal"]) >= 0.12:
        diur_imp = contribs[4]
        candidates.append(
            {
                "key": "diurnal",
                "label": "发布时段",
                "detail": "后续活跃窗较长" if diag["f_diurnal"] > 0 else "后续进入夜间低谷",
                "direction": _direction_from_impact(diur_imp),
                "impact": round(diur_imp, 3),
            }
        )

    candidates.sort(key=lambda item: abs(item["impact"]), reverse=True)
    return candidates[:4]


def resolve_launch_stage(eval_hours: float) -> dict[str, Any]:
    """Map an evaluation age (hours) to BiliPulse's empirical private-to-public launch stage."""
    h = max(0.0, float(eval_hours))
    h_rounded = round(h, 1)
    if h < 1.0:
        return {
            "code": "private_base",
            "label": "私域蓄水期",
            "window": "0–1h",
            "eval_hours": h_rounded,
            "hint": "前 1h 为纯私域首推基线，爆款与普通稿尚未分流，建议 2.5–4h 观察公域闸门",
        }
    if h < 3.0:
        return {
            "code": "gate1_probe",
            "label": "初探验货期",
            "window": "1–3h",
            "eval_hours": h_rounded,
            "hint": "私域结算后切入精准兴趣小池，重点看增速是否止跌与点赞率承接",
        }
    if h < 8.0:
        return {
            "code": "gate2_push",
            "label": "首波推流期",
            "window": "3–8h",
            "eval_hours": h_rounded,
            "hint": "核心公域主推放量窗（拐点中位数 3.8h），关注增速反弹与在线反超首小时",
        }
    if h < 24.0:
        return {
            "code": "gate3_breakout",
            "label": "破圈放量期",
            "window": "8–24h",
            "eval_hours": h_rounded,
            "hint": "97.5% 首次起量发生在 24h 内，此阶段决定能否冲入泛公域破圈大池",
        }
    return {
        "code": "settled",
        "label": "长尾定型期",
        "window": "24h+",
        "eval_hours": h_rounded,
        "hint": "主推周期基本明朗，预测区间收敛，后续以长尾自然流为主",
    }


def forecast_launch_72h(
    target_feat: dict[str, Any],
    peer_feats: list[dict[str, Any]],
    *,
    eval_hours: float,
    hit_play: int,
    target_age_hours: float,
    actual_final_play: int,
) -> dict[str, Any]:
    """Predict 72h play quantiles (P25/P50/P75) and hit probability via calibrated Cand_C_Hybrid."""
    hit_thresh = max(1, int(hit_play))
    age_h = max(0.0, float(target_age_hours))
    raw_play_h = max(0.0, float(target_feat.get("play_h") or 0.0))
    play_h_int = int(round(raw_play_h))
    actual_final = max(0, int(actual_final_play or 0))

    # Filter usable mature peers with valid checkpoint & 72h play
    valid_peers: list[tuple[dict[str, Any], float]] = []
    for pr in peer_feats or ():
        pr_ph = float(pr.get("play_h") or 0.0)
        if pr_ph <= 0.0:
            continue
        pr_p72_raw = pr.get("play_72h")
        if pr_p72_raw is None:
            pr_p72_raw = pr.get("p72")
        if pr_p72_raw is None:
            pr_p72_raw = pr.get("final_play")
        if pr_p72_raw is None:
            continue
        pr_p72 = max(pr_ph, float(pr_p72_raw))
        valid_peers.append((pr, pr_p72))

    req_h = float(eval_hours)

    # Settled >= 72h exact readout when target itself has reached 72h
    if req_h >= 72.0 and age_h >= 71.75:
        settled_play = max(play_h_int, actual_final)
        hit_prob = 100.0 if settled_play >= hit_thresh else 0.0
        settled_signals: list[dict[str, Any]] = [
            {
                "key": "settled_play",
                "label": "72h结算",
                "detail": "已达爆款门槛" if settled_play >= hit_thresh else "未达爆款门槛",
                "direction": "up" if settled_play >= hit_thresh else "neutral",
                "impact": 0.0,
            }
        ]
        like_raw = target_feat.get("like_h")
        if like_raw is not None and raw_play_h >= 20.0:
            lr_pct = min(100.0, max(0.0, float(like_raw)) * 100.0 / raw_play_h)
            settled_signals.append(
                {
                    "key": "like_rate",
                    "label": "结算点赞率",
                    "detail": f"{lr_pct:.1f}%",
                    "direction": "neutral",
                    "impact": 0.0,
                }
            )
        else:
            max_onl = int(round(max(0.0, float(target_feat.get("max_online_h") or 0.0))))
            settled_signals.append(
                {
                    "key": "online",
                    "label": "72h峰值在线",
                    "detail": f"峰值 {max_onl} 在线",
                    "direction": "neutral",
                    "impact": 0.0,
                }
            )
        return {
            "eval_hours": round(req_h, 1),
            "is_backtest": False,
            "is_settled": True,
            "actual_final_play": actual_final,
            "pred_p25": settled_play,
            "pred_p50": settled_play,
            "pred_p75": settled_play,
            "hit_play_threshold": hit_thresh,
            "hit_probability": hit_prob,
            "confidence_score": 100,
            "confidence_level": "very_high",
            "confidence_label": "已满72h结算",
            "peer_train_count": len(valid_peers),
            "model_version": MODEL_VERSION,
            "signals": settled_signals,
        }

    # Clamp evaluation horizon safely into [0.5, 71.5]
    if age_h < 0.5:
        h = 0.5
    elif req_h >= 72.0:
        h = _clamp(age_h, 0.5, 71.5)
    else:
        h = _clamp(req_h, 0.5, 71.5)

    is_backtest = age_h >= 72.0 and h < 72.0
    prior = _interpolate_prior(h)
    p = prior["p"]
    ph_eff = max(10.0, raw_play_h)

    x_t, diag_t = _build_features(target_feat, h)
    zt = _standardize(x_t, prior)

    n = len(valid_peers)
    alpha_mix = n / (n + 3.0)
    w_prior = [prior["w_global"][0]] + [
        (1.0 - alpha_mix) * prior["w_global"][j] + alpha_mix * prior["w_within"][j]
        for j in range(1, p)
    ]

    if n == 0:
        u_hat = sum(w_prior[j] * zt[j] for j in range(p))
        sd = prior["sd_total"] * SD_CAL_SCALE
        z25 = 0.6745
        p25_f = _play_from_u(ph_eff, u_hat - z25 * sd)
        p50_f = max(p25_f, _play_from_u(ph_eff, u_hat))
        p75_f = max(p50_f, _play_from_u(ph_eff, u_hat + z25 * sd))
        if raw_play_h >= hit_thresh:
            hp_raw = 1.0
        else:
            hp_raw = 1.0 - _norm_cdf((_u_from_play(float(hit_thresh), ph_eff) - u_hat) / max(1e-4, sd))
        z_ref = [1.0] + [0.0] * (p - 1)
        w_eff = w_prior
    else:
        Z_p: list[list[float]] = []
        u_p: list[float] = []
        for pr, pr_p72 in valid_peers:
            x_pr, _ = _build_features(pr, h)
            Z_p.append(_standardize(x_pr, prior))
            u_p.append(_u_from_play(pr_p72, max(10.0, float(pr["play_h"]))))

        lambdas = [prior["kappa_eb"]] + [LAMBDA_ACC_SLOPE] * (p - 1)
        w_acc = _fit_huber_ridge(
            Z_p,
            u_p,
            lambdas,
            prior_w=w_prior,
            delta=HUBER_K * prior["sd_within"],
            iters=2,
        )
        u_base_t = sum(w_acc[j] * zt[j] for j in range(p))

        res_p = [u_p[i] - sum(w_acc[j] * Z_p[i][j] for j in range(p)) for i in range(n)]
        dof_ratio = math.sqrt(
            n / max(1.0, n - min(n * 0.35, 1.0 + n / (n + LAMBDA_ACC_SLOPE) * (p - 1)))
        )

        imp = [abs(prior["w_within"][j]) + 0.04 for j in range(1, p)]
        imp_s = sum(imp)
        imp = [x / imp_s for x in imp]

        emp_centers: list[float] = []
        emp_ws: list[float] = []
        denom_k = 2.0 * (SIGMA_KNN ** 2) / (p - 1)
        for i, zp in enumerate(Z_p):
            d2 = sum(imp[j - 1] * ((zt[j] - zp[j]) ** 2) for j in range(1, p))
            k_w = math.exp(-d2 / denom_k)
            emp_centers.append(u_base_t + res_p[i] * dof_ratio * SD_CAL_SCALE)
            emp_ws.append(max(1e-6, k_w))

        sw = sum(emp_ws)
        n_eff = (sw * sw) / max(1e-12, sum(w * w for w in emp_ws))

        sd_emp = _robust_sd(res_p, fallback=prior["sd_within"]) * dof_ratio
        w_var = n / (n + 6.0)
        sd_base = math.sqrt((1.0 - w_var) * (prior["sd_within"] ** 2) + w_var * (sd_emp ** 2))
        sd_base *= math.sqrt(1.0 + 1.0 / (n + prior["kappa_eb"])) * SD_CAL_SCALE

        gamma = n_eff / (n_eff + KAPPA_Q)
        emp_sd = max(0.05, 0.48 * sd_base * (n_eff ** -0.2))

        u25 = _invert_mixture_cdf(0.25, u_base_t, sd_base, emp_centers, emp_ws, emp_sd, gamma)
        u50 = _invert_mixture_cdf(0.50, u_base_t, sd_base, emp_centers, emp_ws, emp_sd, gamma)
        u75 = _invert_mixture_cdf(0.75, u_base_t, sd_base, emp_centers, emp_ws, emp_sd, gamma)
        p25_f = _play_from_u(ph_eff, u25)
        p50_f = max(p25_f, _play_from_u(ph_eff, u50))
        p75_f = max(p50_f, _play_from_u(ph_eff, u75))
        if raw_play_h >= hit_thresh:
            hp_raw = 1.0
        else:
            hp_raw = 1.0 - _mixture_cdf(
                _u_from_play(float(hit_thresh), ph_eff),
                u_base_t,
                sd_base,
                emp_centers,
                emp_ws,
                emp_sd,
                gamma,
            )
        z_ref = [1.0] + [sum(zp[j] for zp in Z_p) / n for j in range(1, p)]
        w_eff = w_acc

    # Guarantee integer monotonicity and pred_p25 >= play_h
    pred_p25 = max(play_h_int, int(round(p25_f)))
    pred_p50 = max(pred_p25, int(round(p50_f)))
    pred_p75 = max(pred_p50, int(round(p75_f)))
    hit_probability = 100.0 if raw_play_h >= hit_thresh else round(_clamp(hp_raw * 100.0, 0.0, 100.0), 1)

    conf_score, conf_level, conf_label = _compute_confidence(
        h, float(pred_p25), float(pred_p50), float(pred_p75), n, age_h
    )
    signals = _build_signals(h, diag_t, zt, z_ref, w_eff)

    return {
        "eval_hours": round(h, 1),
        "is_backtest": is_backtest,
        "is_settled": False,
        "actual_final_play": actual_final,
        "pred_p25": pred_p25,
        "pred_p50": pred_p50,
        "pred_p75": pred_p75,
        "hit_play_threshold": hit_thresh,
        "hit_probability": hit_probability,
        "confidence_score": conf_score,
        "confidence_level": conf_level,
        "confidence_label": conf_label,
        "peer_train_count": n,
        "model_version": MODEL_VERSION,
        "signals": signals,
    }
