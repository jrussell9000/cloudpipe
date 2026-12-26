"""The accepted field's deliverable (add-fasttrack-gradwarp-recovery 5.3).

The spec ("The field is delivered in the form the pipeline applies") asks for:
- the pull-back's coefficients and **its inverse's**, with the basis definition;
- an evaluator on any image grid with region-of-validity clamping (`evaluate`), which on an
  oblique 2D EPI grid gives the same displacement at each scanner position as on a 3D grid;
- a gridded copy in scanner RAS over the region of validity (`gridded`);
- provenance: the coil-model key, the training scanner state, the region of validity, the
  held-out accuracy and a content hash (`provenance`).

Forward and inverse must compose to the identity within 0.05 mm RMS over the region of
validity (`identity_error`). Nothing is written until `assert_no_identifiers` has passed over
every output, against the pod's real subject IDs and serials.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Iterable, Mapping

import numpy as np

from gradwarp import apply
from gradwarp import shfield as sh

COIL_MODEL = "siemens-prisma"
SCANNER_STATE = "ND"
IDENTITY_LIMIT_MM = 0.05
METHOD = (
    "An empirical estimate of the Siemens Prisma gradient nonlinearity correction, recovered "
    "from paired ABCD T1w images (raw FastTrack DICOM versus DAIC's minimally processed T1w) "
    "by per-session registration and one spherical-harmonic fit across sessions. It is not a "
    "manufacturer's coefficient set, and holds no participant data."
)


def fit_points(points: np.ndarray, disp: np.ndarray, order: int, r0: float = sh.R0_MM) -> sh.Field:
    """Least squares of a displacement on points, no per-session rigid term, full order 1.

    For the inverse map, which is a function on its own and has no rigid nuisance. Order 0 is
    still left out: the inverse of a field with no constant term has none to first order.
    """
    x = sh.basis(points, order, r0)
    coef, *_ = np.linalg.lstsq(x, np.asarray(disp, float), rcond=None)
    return sh.Field(order=order, coef=coef, r0=r0)


def inverse_field(
    field: sh.Field, r_valid_mm: float, step_mm: float = 5.0, extra_order: int = 2
) -> sh.Field:
    """The push-forward (acquired -> corrected) as its own expansion.

    It is fitted to the fixed-point inverse `field.corrected(q) − q` on a grid of acquired
    positions inside the region of validity. Composition raises the order, so the inverse gets
    `extra_order` more than the field, capped at 9.
    """
    q = sh.sphere_points(r_valid_mm, step_mm)
    g = field.corrected(q) - q
    return fit_points(q, g, min(field.order + extra_order, 9), field.r0)


def identity_error(
    field: sh.Field, inverse: sh.Field, r_valid_mm: float, step_mm: float = 5.0
) -> float:
    """RMS of |inverse(forward(p)) − p| over the region of validity, mm."""
    p = sh.sphere_points(r_valid_mm, step_mm)
    q = field.acquired(p)
    back = q + inverse(q)
    return float(np.sqrt(np.mean(np.sum((back - p) ** 2, axis=1))))


def evaluate(field: sh.Field, affine: np.ndarray, shape, r_valid_mm: float, coarse: int = 4):
    """The pull-back on an image grid, (shape..., 3) mm, clamped; and the voxels beyond."""
    shape3 = tuple(shape[:3]) + (1,) * (3 - len(shape[:3]))
    return apply.displacement_on_grid(field, affine, shape3, r_valid_mm, coarse)


def gridded(
    field: sh.Field, r_valid_mm: float, step_mm: float = 4.0
) -> tuple[np.ndarray, np.ndarray]:
    """(the field on a scanner-RAS cube, (X, Y, Z, 3) float32, NaN beyond validity; its affine)."""
    ax = np.arange(-r_valid_mm, r_valid_mm + step_mm / 2, step_mm)
    g = np.stack(np.meshgrid(ax, ax, ax, indexing="ij"), axis=-1)
    flat = g.reshape(-1, 3)
    vals = field(flat)
    vals[np.linalg.norm(flat, axis=1) > r_valid_mm] = np.nan
    affine = np.diag([step_mm, step_mm, step_mm, 1.0])
    affine[:3, 3] = -r_valid_mm
    return vals.reshape(*g.shape).astype(np.float32), affine


def _canonical(obj) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()


def field_document(field: sh.Field, inverse: sh.Field, r_valid_mm: float) -> dict:
    return {
        "coil_model": COIL_MODEL,
        "pull_back": field.to_dict(),
        "push_forward": {
            **inverse.to_dict(),
            "direction": "push-forward: acquired scanner position -> corrected position",
        },
        "region_of_validity_mm": r_valid_mm,
    }


def content_hash(doc: Mapping) -> str:
    return "sha256:" + hashlib.sha256(_canonical(doc)).hexdigest()


def provenance(
    doc: Mapping,
    *,
    counts: Mapping,
    accuracy: Mapping,
    control: Mapping,
    code_version: str,
    identity_mm: float,
) -> dict:
    """The provenance record. `counts`/`accuracy`/`control` come from fit/report.json."""
    return {
        "method": METHOD,
        "coil_model": COIL_MODEL,
        "training_scanner_state": SCANNER_STATE,
        "stratum": "Siemens Prisma, syngo MR VE11C, ABCD 7.0 mr_y_adm__info",
        "frame": "DICOM patient RAS mm, head-first supine, origin at isocentre",
        "region_of_validity_mm": doc["region_of_validity_mm"],
        "order": doc["pull_back"]["order"],
        "inverse_order": doc["push_forward"]["order"],
        "forward_inverse_identity_rms_mm": identity_mm,
        "counts": dict(counts),
        "held_out_accuracy": dict(accuracy),
        "positive_control": dict(control),
        "code_version": code_version,
        "content_hash": content_hash(doc),
        "publication": "Not to be published outside this deployment until the operator confirms the ABCD/NBDC data use terms permit it (task 1.1).",
    }


def assert_no_identifiers(blobs: Mapping[str, bytes], forbidden: Iterable[str]) -> None:
    """Raise if any output contains any forbidden string (a subject ID, session label with an
    ID, or device serial known in the pod). Case-insensitive; empty strings are ignored.

    Whole tokens only: a numeric serial such as 66001 must not match inside a coefficient like
    0.13660012, which a plain substring test would.
    """
    needles = sorted(
        {f.strip().lower() for f in forbidden if f and f.strip()}, key=len, reverse=True
    )
    pats = [re.compile(rf"(?<![0-9a-z]){re.escape(n)}(?![0-9a-z])") for n in needles]
    for name, blob in blobs.items():
        text = blob.decode("latin-1").lower()
        for p in pats:
            if p.search(text):
                raise ValueError(f"an identifier appears in {name}")
