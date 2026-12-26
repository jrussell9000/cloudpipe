"""The pilot's human-readable report (add-fasttrack-gradwarp-recovery 5.4).

Renders `fit/report.json` (written by fit.py decide) as Markdown that downstream readers can
use without the per-session data. It covers what the spec's "The outcome is reported"
requirement lists:
- the outcome, and every criterion's value against its threshold, naming each failure and
  by how much;
- the basis order;
- the field's RMS and maximum over the 100 mm sphere and over the region of validity;
- the positive control's error and the noise floor;
- per-scanner residuals, by index only;
- session counts;
- the NBDC request count.

Pure: it takes the report dict and returns text, so it runs anywhere and holds no identifier.
Usage: `python -m gradwarp.report report.json > report.md`.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Mapping


def _mm(v, nd: int = 3) -> str:
    return "n/a" if v is None else f"{v:.{nd}f} mm"


def _pct(v) -> str:
    return "n/a" if v is None else f"{100 * v:.1f}%"


def _verdict(passed: bool) -> str:
    return "**pass**" if passed else "**FAIL**"


def criteria_rows(r: Mapping) -> list[tuple[str, str, str, bool, str]]:
    """(criterion, measured, threshold, passed, how far from the bar)."""
    c1, c2, c3 = (r["criteria"][k] for k in ("1", "2", "3"))
    ratio = c1.get("W_after_over_W_before")
    rows = [
        (
            "1a. Warp above the noise floor removed",
            f"W_after / W_before = {ratio:.3f}" if ratio is not None else "W_before is 0",
            f"≤ {c1['threshold_ratio']}",
            bool(c1["displacement_passed"]),
            "" if ratio is None else f"{ratio - c1['threshold_ratio']:+.3f}",
        ),
        (
            "1b. NCC with DAIC's T1w improved",
            f"{c1['ncc_improved']}/{c1['ncc_sessions']} ({_pct(c1['ncc_fraction'])})",
            f"≥ {_pct(c1['ncc_threshold'])}",
            bool(c1["ncc_passed"]),
            f"{100 * (c1['ncc_fraction'] - c1['ncc_threshold']):+.1f} points",
        ),
        (
            "2. Stable across training halves",
            f"halves differ {_pct(c2['fraction'])} of the field",
            f"≤ {_pct(c2['threshold'])}",
            bool(c2["passed"]),
            f"{100 * (c2['fraction'] - c2['threshold']):+.1f} points",
        ),
        (
            "3. Holds across head positions",
            f"upper-95% increase {_mm(c3['upper95_increase_mm'])} over {c3['distance_range_mm']:.0f} mm",
            f"< {_mm(c3['threshold_mm'], 1)}",
            bool(c3["passed"]),
            f"{c3['upper95_increase_mm'] - c3['threshold_mm']:+.3f} mm",
        ),
    ]
    return rows


def render(r: Mapping) -> str:
    c1 = r["criteria"]["1"]
    f = r["field"]
    out = [
        "# Gradient nonlinearity field recovery: Siemens Prisma (VE11C)",
        "",
        f"**Outcome: `{r['outcome']}`**"
        + (f". Failing: {', '.join(r['failing_criteria'])}." if r["failing_criteria"] else "."),
        "",
        str(r.get("description", "")),
        "",
        "## Acceptance criteria (confirmed before the run)",
        "",
        "| Criterion | Measured | Threshold | Result | Margin to the bar |",
        "|---|---|---|---|---|",
    ]
    for name, measured, thr, passed, margin in criteria_rows(r):
        out.append(f"| {name} | {measured} | {thr} | {_verdict(passed)} | {margin} |")
    nf = r["not_found_test"]
    out += [
        "",
        f"Criterion 1's inputs, pooled over held-out sessions: R_rigid {_mm(c1['R_rigid_mm'])}, "
        f"R_corr {_mm(c1['R_corr_mm'])}, noise floor N {_mm(c1['N_mm'])}, so "
        f"W_before {_mm(c1['W_before_mm'])} and W_after {_mm(c1['W_after_mm'])}.",
        "",
        f"`not_found` test: the training field's RMS over the training heads is "
        f"{_mm(nf['field_rms_head_mm'])}, against the noise floor's {_mm(nf['noise_floor_mm'])}.",
        "",
        "## The field",
        "",
        f"- Basis order {r['order']} (the lowest mean cross-validation error over orders 3–9, on training only).",
        "- Cross-validation, mean held-out residual: "
        + ", ".join(f"order {o} {v['mean_mm']:.3f}" for o, v in r["cv"].items())
        + " mm.",
        f"- Over the 100 mm sphere: RMS {_mm(f['field_rms_100mm_mm'])}, maximum {_mm(f['field_max_100mm_mm'], 2)}.",
        f"- Region of validity: {f['region_of_validity_mm']:.0f} mm from isocentre. "
        f"Over it: RMS {_mm(f['field_rms_validity_mm'])}, maximum {_mm(f['field_max_validity_mm'], 2)}.",
        "",
        "## Positive control and noise floor",
        "",
        f"- Positive control ({r['positive_control']['method']}): the known synthetic field was "
        f"recovered to {_pct(r['positive_control']['error_fraction_100mm'])} of its RMS (bar 25%).",
        f"- Registration noise floor: median {_mm(r['positive_control']['noise_floor_median_mm'])} "
        f"per session; pooled N {_mm(c1['N_mm'])}.",
        "",
        "## Per-scanner residuals (mean per-session RMS, rigid only → corrected)",
        "",
        "| Scanner | Held out | Training |",
        "|---|---|---|",
    ]
    for name, d in r["per_scanner"].items():
        cells = []
        for k in ("held_out", "training"):
            v = d.get(k, {})
            if v.get("n"):
                cells.append(
                    f"n={v['n']}: {v['rigid_mean_mm']:.3f} → {v['corrected_mean_mm']:.3f} mm"
                )
            else:
                cells.append("none")
        out.append(f"| {name} | {cells[0]} | {cells[1]} |")
    cnt = r["counts"]
    out += [
        "",
        "## Counts",
        "",
        f"- Fetched {cnt['fetched']}, excluded at fetch {cnt['fetch_excluded']}.",
        f"- Trained on {cnt['train']}, held out {cnt['held_out']}.",
        f"- Registrations missing: {len(cnt['missing'])}; nonlinear stage worse than rigid: "
        f"{len(cnt['nonlinear_worse_than_rigid'])}; NCC missing: {len(cnt['ncc_missing'])}.",
        f"- NBDC requests: {sum(v for k, v in r['nbdc_requests'].items() if k != 'source' and v is not None)} "
        f"({', '.join(f'{k} {v}' for k, v in r['nbdc_requests'].items() if k != 'source' and v is not None)})"
        + (
            "; not recorded here: "
            + ", ".join(k for k, v in r["nbdc_requests"].items() if v is None)
            if any(v is None for v in r["nbdc_requests"].values())
            else ""
        )
        + ".",
        "",
    ]
    return "\n".join(out)


def main() -> None:
    with open(sys.argv[1]) as fh:
        sys.stdout.write(render(json.load(fh)))


if __name__ == "__main__":
    main()
