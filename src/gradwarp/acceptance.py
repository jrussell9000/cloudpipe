"""The confirmed acceptance rule, as code (add-fasttrack-gradwarp-recovery 1.2, 5.1, 5.2).

Every definition here was recorded in tasks.md (5.1) and committed before any held-out
result existed. The spec's rule:

1. **Explains the residual above the noise floor.** On held-out sessions, pooled:
   `W_before = sqrt(R_rigid² − N²)`, `W_after = sqrt(max(R_corr² − N², 0))`, and
   `W_after ≤ 0.5 · W_before`. NCC with DAIC's T1w must improve over rigid-only in at least
   90% of held-out sessions.
2. **Stable.** Fields fitted on two disjoint subject halves of training differ by RMS ≤ 25%
   of the training field's RMS over the 100 mm sphere.
3. **Holds across head positions.** OLS of each held-out session's post-correction residual
   RMS on its head centroid's distance from isocentre. `(slope + t₀.₉₇₅·SE) · range < 0.1 mm`.

`not_found` if the training field's RMS over the head region (the training samples) is below
N. Otherwise `inconclusive`, naming every failing criterion.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np
from scipy import stats

from gradwarp import shfield as sh

HELD_OUT_FRACTION = 0.3
WARP_FRACTION = 0.5
NCC_FRACTION = 0.9
STABILITY_FRACTION = 0.25
TREND_LIMIT_MM = 0.1
#: Task 5.2b (2026-11-13, recorded before the fresh sessions were fetched): a pair whose
#: rigid-stage NCC with DAIC's T1w is below this is excluded as `pair_mismatch`. It lies
#: below every training pair (minimum 0.806).
PAIR_NCC_MIN = 0.80
#: Task 5.2b: the region of validity is this percentile of the training samples' radius.
VALIDITY_PERCENTILE = 95.0


def pair_mismatch(metrics: dict) -> bool:
    """The pair differs from DAIC's image by more than any coil field could explain."""
    return metrics["ncc_rigid"] < PAIR_NCC_MIN


def region_of_validity(points: np.ndarray, percentile: float = VALIDITY_PERCENTILE) -> float:
    """The `percentile`-th percentile of the sample positions' distance from isocentre, mm."""
    return float(np.percentile(np.linalg.norm(np.asarray(points, float), axis=1), percentile))


def split_groups(
    groups: Sequence[int], seed: int, held_out: float = HELD_OUT_FRACTION
) -> tuple[set, set]:
    """(training groups, held-out groups): a seeded permutation of distinct groups,
    `round(held_out · n)` of them held out. No group is in both."""
    distinct = sorted(set(groups))
    order = np.random.default_rng(seed).permutation(distinct)
    k = int(round(held_out * len(distinct)))
    held = {int(g) for g in order[:k]}
    return {g for g in distinct if g not in held}, held


def halves(groups: Sequence[int], seed: int) -> tuple[set, set]:
    """Two disjoint halves of the training groups, for criterion 2."""
    a, b = split_groups(groups, seed, held_out=0.5)
    return a, b


def pooled_rms(per_session: Sequence[tuple[float, int]]) -> float:
    """RMS over all samples, from (session RMS, session sample count) pairs."""
    num = sum(r * r * n for r, n in per_session)
    den = sum(n for _, n in per_session)
    return math.sqrt(num / den)


def warp_above_floor(r: float, n: float) -> float:
    return math.sqrt(max(r * r - n * n, 0.0))


@dataclass(frozen=True)
class Criterion:
    name: str
    passed: bool
    value: dict

    def to_dict(self) -> dict:
        return {"name": self.name, "passed": self.passed, **self.value}


def criterion1(
    rigid: Sequence[tuple[float, int]],
    corrected: Sequence[tuple[float, int]],
    noise_floor: float,
    ncc_pairs: Sequence[tuple[float, float]],
) -> Criterion:
    """`rigid`/`corrected`: per held-out session (RMS mm, samples); `ncc_pairs`: per held-out
    session (NCC rigid-only, NCC corrected)."""
    r_rigid, r_corr = pooled_rms(rigid), pooled_rms(corrected)
    w_before = warp_above_floor(r_rigid, noise_floor)
    w_after = warp_above_floor(r_corr, noise_floor)
    improved = sum(c > r for r, c in ncc_pairs)
    frac = improved / len(ncc_pairs) if ncc_pairs else 0.0
    disp_ok = w_before > 0 and w_after <= WARP_FRACTION * w_before
    ncc_ok = frac >= NCC_FRACTION
    return Criterion(
        "1_explains_residual",
        bool(disp_ok and ncc_ok),
        {
            "R_rigid_mm": r_rigid,
            "R_corr_mm": r_corr,
            "N_mm": noise_floor,
            "W_before_mm": w_before,
            "W_after_mm": w_after,
            "W_after_over_W_before": (w_after / w_before) if w_before > 0 else None,
            "threshold_ratio": WARP_FRACTION,
            "displacement_passed": bool(disp_ok),
            "ncc_improved": improved,
            "ncc_sessions": len(ncc_pairs),
            "ncc_fraction": frac,
            "ncc_threshold": NCC_FRACTION,
            "ncc_passed": bool(ncc_ok),
        },
    )


def criterion2(full: sh.Field, half_a: sh.Field, half_b: sh.Field, sphere: np.ndarray) -> Criterion:
    diff = sh.rms_difference(half_a, half_b, sphere)
    ref = sh.rms(full, sphere)
    frac = diff / ref if ref > 0 else math.inf
    return Criterion(
        "2_stable",
        bool(frac <= STABILITY_FRACTION),
        {
            "half_difference_rms_mm": diff,
            "field_rms_mm": ref,
            "fraction": frac,
            "threshold": STABILITY_FRACTION,
        },
    )


def criterion3(distance_mm: Sequence[float], residual_mm: Sequence[float]) -> Criterion:
    x, y = np.asarray(distance_mm, float), np.asarray(residual_mm, float)
    fit = stats.linregress(x, y)
    span = float(x.max() - x.min())
    t = stats.t.ppf(0.975, len(x) - 2)
    upper = (fit.slope + t * fit.stderr) * span
    return Criterion(
        "3_head_position",
        bool(upper < TREND_LIMIT_MM),
        {
            "slope_mm_per_mm": float(fit.slope),
            "slope_se": float(fit.stderr),
            "distance_range_mm": span,
            "predicted_increase_mm": float(fit.slope * span),
            "upper95_increase_mm": float(upper),
            "threshold_mm": TREND_LIMIT_MM,
            "n": len(x),
        },
    )


def outcome(
    field_rms_head_mm: float, noise_floor: float, criteria: Sequence[Criterion]
) -> tuple[str, list[str]]:
    """('accepted' | 'not_found' | 'inconclusive', failing criterion names)."""
    if field_rms_head_mm < noise_floor:
        return "not_found", []
    failing = [c.name for c in criteria if not c.passed]
    return ("accepted" if not failing else "inconclusive"), failing
