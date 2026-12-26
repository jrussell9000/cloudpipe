#!/usr/bin/env python3
"""Fit the billed-cost split weights from the EC2 on-demand price list.

    pixi run python scripts/fit_split_weights.py --version 2026-12-25.1

Writes `src/metrics/split_weights_table.py`, the versioned table that
`src/metrics/split_weights.py` reads (openspec replace-kubecost-with-billed-cost,
D4.1, task 4.2). The billed cost of an instance-day is split into CPU, memory and
GPU portions in the ratio `a·vCPU : b·GiB : g·GPU`. These weights only move dollars
between the component columns, never into or out of the total, so they need to be
reasonable rather than exact.

WHY NOT A FIT PER FAMILY. Inside one family every size has the same GiB per vCPU
(`m7g` is 4:1 from `medium` to `16xlarge`), so price = a·vCPU + b·GiB has no unique
solution there: any (a, b) on one line fits all of them. The smallest set that does
determine both is a family's c/m/r siblings, which share a processor and a generation
but differ in memory per vCPU (`c7g` 2:1, `m7g` 4:1, `r7g` 8:1). So:

- a SIBLING GROUP is the family name with its class letter dropped (`c7g`, `m7g`,
  `r7g` -> `7g`; `c8i-flex`, `m8i-flex` -> `8i-flex`), fitted by least squares over
  every size of every member, when its sizes span more than one GiB:vCPU ratio and
  both fitted rates are positive;
- every other family (burstable `t*`, storage `i*`, the GPU families) and any group
  whose fit fails takes the REGIONAL (a, b), one least-squares fit over all c/m/r
  sizes in the region;
- a GPU family's `g` is the median over its sizes of what is left of the price after
  the regional CPU and memory, per GPU. A family whose remainder is not positive
  falls back to the regional median `g`.

The on-demand list price is the basis even though every pipeline node pool is spot:
spot prices move hourly and per AZ, but the CPU:memory ratio they are set against is
the on-demand one, which is also what the CUR's `pricing_public_on_demand_cost`
reports. Linux, shared tenancy, no pre-installed software, capacity status `Used`.

Read-only: one paged `pricing:GetProducts` scan of the region (~a minute).
"""

from __future__ import annotations

import argparse
import json
import re
import statistics
import sys
from collections import defaultdict
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
OUT = REPO / "src" / "metrics" / "split_weights_table.py"
sys.path.insert(0, str(REPO / "src" / "metrics"))

# The Pricing API's own endpoint regions; the price list it serves covers all regions.
PRICING_ENDPOINT_REGION = "us-east-1"
SIBLING_CLASSES = ("c", "m", "r")
FAMILY = re.compile(r"^([a-z]+)(\d+)([a-z0-9-]*)$")


def family_of(instance_type: str) -> str:
    return instance_type.split(".", 1)[0]


def split_family(family: str) -> tuple[str, str] | None:
    """`c8i-flex` -> ("c", "8i-flex"), or None for names outside the usual pattern."""
    m = FAMILY.match(family)
    if not m:
        return None
    return m.group(1), m.group(2) + m.group(3)


def _number(text: str) -> float:
    """'16 GiB' / '32.0 GiB' / '8' / '' -> float (0.0 when absent or NA)."""
    m = re.match(r"^\s*([0-9]*\.?[0-9]+)", text or "")
    return float(m.group(1)) if m else 0.0


def fetch_prices(region: str) -> dict[str, tuple[float, float, float, float]]:
    """{instance type: (vcpu, GiB, gpus, on-demand USD per hour)} for one region."""
    import boto3

    client = boto3.client("pricing", region_name=PRICING_ENDPOINT_REGION)
    filters = [
        {"Type": "TERM_MATCH", "Field": "regionCode", "Value": region},
        {"Type": "TERM_MATCH", "Field": "operatingSystem", "Value": "Linux"},
        {"Type": "TERM_MATCH", "Field": "tenancy", "Value": "Shared"},
        {"Type": "TERM_MATCH", "Field": "preInstalledSw", "Value": "NA"},
        {"Type": "TERM_MATCH", "Field": "capacitystatus", "Value": "Used"},
        {"Type": "TERM_MATCH", "Field": "licenseModel", "Value": "No License required"},
    ]
    out: dict[str, tuple[float, float, float, float]] = {}
    for page in client.get_paginator("get_products").paginate(
        ServiceCode="AmazonEC2", Filters=filters
    ):
        for raw in page["PriceList"]:
            item = json.loads(raw)
            attrs = item["product"]["attributes"]
            itype = attrs.get("instanceType")
            if not itype:
                continue
            usd = None
            for term in item.get("terms", {}).get("OnDemand", {}).values():
                for dim in term.get("priceDimensions", {}).values():
                    if dim.get("unit") == "Hrs":
                        usd = float(dim["pricePerUnit"]["USD"])
            if not usd:
                continue
            out[itype] = (
                _number(attrs.get("vcpu", "")),
                _number(attrs.get("memory", "")),
                _number(attrs.get("gpu", "")),
                usd,
            )
    return out


def least_squares(rows: list[tuple[float, float, float]]) -> tuple[float, float] | None:
    """Fit price = a·vcpu + b·GiB (no intercept) over (vcpu, GiB, price) rows."""
    svv = sum(v * v for v, _, _ in rows)
    smm = sum(m * m for _, m, _ in rows)
    svm = sum(v * m for v, m, _ in rows)
    svp = sum(v * p for v, _, p in rows)
    smp = sum(m * p for _, m, p in rows)
    det = svv * smm - svm * svm
    if abs(det) < 1e-9 * max(svv * smm, 1.0):
        return None
    a = (svp * smm - smp * svm) / det
    b = (smp * svv - svp * svm) / det
    return a, b


def _rows(prices: dict[str, tuple[float, float, float, float]]):
    """(sibling-group rows, family rows) from the price list."""
    groups: dict[str, list[tuple[float, float, float]]] = defaultdict(list)
    families: dict[str, list[tuple[float, float, float, float]]] = defaultdict(list)
    for itype, (vcpu, mem, gpus, usd) in prices.items():
        if vcpu <= 0 or mem <= 0:
            continue
        fam = family_of(itype)
        families[fam].append((vcpu, mem, gpus, usd))
        parts = split_family(fam)
        if parts and parts[0] in SIBLING_CLASSES and gpus == 0:
            groups[parts[1]].append((vcpu, mem, usd))
    return groups, families


def _group_fits(groups) -> dict[str, tuple[float, float]]:
    """Each sibling group's (a, b), where its sizes determine one and both are positive."""
    out: dict[str, tuple[float, float]] = {}
    for key, rows in groups.items():
        if len({round(m / v, 3) for v, m, _ in rows}) < 2:
            continue
        ab = least_squares(rows)
        if ab and min(ab) > 0:
            out[key] = ab
    return out


def _gpu_fits(families, ra: float, rb: float) -> dict[str, float]:
    """Each GPU family's median per-GPU remainder after the regional CPU and memory."""
    out: dict[str, float] = {}
    for fam, rows in families.items():
        per_gpu = [(usd - ra * v - rb * m) / g for v, m, g, usd in rows if g > 0]
        if per_gpu:
            out[fam] = statistics.median(per_gpu)
    return out


def fit(prices: dict[str, tuple[float, float, float, float]]) -> dict:
    groups, families = _rows(prices)
    regional = least_squares([r for rows in groups.values() for r in rows])
    if regional is None or min(regional) <= 0:
        sys.exit(f"regional fit failed: {regional}")
    ra, rb = regional
    group_fit = _group_fits(groups)
    gpu_g = _gpu_fits(families, ra, rb)
    positive = [g for g in gpu_g.values() if g > 0]
    regional_g = statistics.median(positive) if positive else 0.0

    table: dict[str, tuple[float, float, float, str]] = {}
    for fam, rows in sorted(families.items()):
        parts = split_family(fam)
        if any(g > 0 for _, _, g, _ in rows):
            g = gpu_g.get(fam, 0.0)
            table[fam] = (
                (ra, rb, g, "gpu-family") if g > 0 else (ra, rb, regional_g, "gpu-regional")
            )
        elif parts and parts[0] in SIBLING_CLASSES and parts[1] in group_fit:
            a, b = group_fit[parts[1]]
            table[fam] = (a, b, 0.0, f"siblings:{parts[1]}")
        else:
            table[fam] = (ra, rb, 0.0, "regional")
    return {"regional": (ra, rb, regional_g), "families": table, "n_types": len(prices)}


def render(result: dict, version: str) -> str:
    ra, rb, rg = result["regional"]
    lines = [
        '"""Generated by scripts/fit_split_weights.py — do not edit by hand.',
        "",
        "Per-family (a, b, g) in USD per vCPU-hour, GiB-hour and GPU-hour, fitted to the",
        f"deployment region's on-demand Linux price list ({result['n_types']} instance types).",
        "`VERSION` dates the fit. Refit with the script for a deployment in another region.",
        "The fourth field says what each family's (a, b) came from. See the script's",
        "docstring for the method and src/metrics/split_weights.py for how it is read.",
        '"""',
        "",
        f'VERSION = "{version}"',
        f"REGIONAL = ({ra:.8f}, {rb:.8f}, {rg:.8f})",
        "",
        "FAMILIES: dict[str, tuple[float, float, float, str]] = {",
    ]
    for fam, (a, b, g, basis) in result["families"].items():
        lines.append(f'    "{fam}": ({a:.8f}, {b:.8f}, {g:.8f}, "{basis}"),')
    lines.append("}")
    return "\n".join(lines) + "\n"


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--version", required=True, help="stamped on every row as split_weights_version")
    p.add_argument("--region", default=None, help="default: this deployment's region")
    p.add_argument("--prices", type=Path, help="read a saved {type: [vcpu, GiB, gpus, usd]} JSON")
    p.add_argument("--save-prices", type=Path, help="also save the fetched prices as JSON")
    args = p.parse_args()

    if args.prices:
        prices = {k: tuple(v) for k, v in json.loads(args.prices.read_text()).items()}
    else:
        import deployment_env  # type: ignore[import-not-found]

        prices = fetch_prices(args.region or deployment_env.region())
    if args.save_prices:
        args.save_prices.write_text(json.dumps(prices, indent=0, sort_keys=True))
    result = fit(prices)  # type: ignore[arg-type]
    OUT.write_text(render(result, args.version))
    bases = defaultdict(int)
    for *_, basis in result["families"].values():
        bases[basis.split(":")[0]] += 1
    print(f"wrote {OUT.relative_to(REPO)}: {len(result['families'])} families {dict(bases)}")
    ra, rb, rg = result["regional"]
    print(f"regional a={ra:.5f} b={rb:.5f} g={rg:.5f}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
