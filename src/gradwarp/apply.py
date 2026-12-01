"""Apply a pull-back field to an image (add-fasttrack-gradwarp-recovery 5.2's NCC check).

The field maps a corrected scanner position p to the acquired position q = p + F(p). An image
acquired with the warp is A; the corrected image on the same grid is C(p) = A(p + F(p)). The
field is smooth on a 100 mm scale, so it is evaluated on a coarse grid (`coarse` voxels) and
interpolated (cubic). That keeps memory to a few arrays the size of the image.
- **Measured cost** (2026-11-13), at `coarse=4` with an order-4 test field: 0.003–0.005 mm RMS.
  The maximum is 0.05 mm, at the corners of a 176×256×256 grid about 200 mm from isocentre,
  where that field reaches 10 mm. `coarse=2` halves the error.
- **In practice** the region-of-validity clamp caps the field long before those corners.
"""

from __future__ import annotations

import numpy as np
from scipy import ndimage

from gradwarp import shfield as sh


def _coarse_ras(affine: np.ndarray, shape, step: int) -> np.ndarray:
    """RAS of every `step`-th voxel index, reaching at least the last voxel on each axis."""
    axes = [np.arange(0, n + step, step, dtype=float) for n in shape]
    idx = np.stack(np.meshgrid(*axes, indexing="ij"), axis=-1)
    return idx @ affine[:3, :3].T + affine[:3, 3]


def displacement_on_grid(
    field: sh.Field, affine: np.ndarray, shape, r_valid_mm: float, coarse: int = 4
) -> tuple[np.ndarray, int]:
    """(F at every voxel, (shape..., 3) mm; approximate voxels beyond the region of validity)."""
    cras = _coarse_ras(affine, shape, coarse)
    cshape = cras.shape[:-1]
    d, beyond = field.clamped(cras.reshape(-1, 3), r_valid_mm)
    d = d.reshape(*cshape, 3)
    full_idx = np.stack(
        np.meshgrid(*[np.arange(n, dtype=float) for n in shape], indexing="ij"), axis=-1
    )
    frac = (full_idx / coarse).reshape(-1, 3).T
    out = np.empty((*shape, 3))
    for c in range(3):
        out[..., c] = ndimage.map_coordinates(d[..., c], frac, order=3, mode="nearest").reshape(
            shape
        )
    return out, int(beyond.sum()) * coarse**3


def correct_image(
    data: np.ndarray, affine: np.ndarray, field: sh.Field, r_valid_mm: float, coarse: int = 4
) -> tuple[np.ndarray, int]:
    """(C on A's grid, approximate voxel count beyond the region of validity)."""
    shape = data.shape[:3]
    disp, beyond = displacement_on_grid(field, affine, shape, r_valid_mm, coarse)
    idx = np.stack(np.meshgrid(*[np.arange(n, dtype=float) for n in shape], indexing="ij"), axis=-1)
    p = idx @ affine[:3, :3].T + affine[:3, 3]
    q = (p + disp).reshape(-1, 3)
    inv = np.linalg.inv(affine)
    vox = q @ inv[:3, :3].T + inv[:3, 3]
    out = ndimage.map_coordinates(
        np.asarray(data, float), vox.T, order=3, mode="constant", cval=0.0
    )
    return out.reshape(shape).astype(np.float32), beyond
