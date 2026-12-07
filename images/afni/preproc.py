"""
preproc.py — BOLD preprocessing pipeline: warp → mask → MNI-space output.

Upstream state of input data (ABCD minimal preprocessing, Hagler et al. 2019):
  The BOLD volumes delivered to this script have already undergone, in order:
  1. Within-scan head motion correction — AFNI 3dvolreg, each frame registered
     to frame 0; motion time courses are provided separately.
  2. B0 distortion correction — reversing-polarity spin-echo fieldmaps;
     displacement field estimated from SE calibration scans, adjusted for
     between-scan head motion, applied to the gradient-echo BOLD series.
  3. Gradient nonlinearity correction — Jovicich et al. (2006).
  4. Between-scan motion correction — each scan cubic-interpolation resampled
     into alignment with the session's middle reference scan (rigid, first
     frame to first frame).
  5. fMRI→T1w registration matrix computed (not applied) — SE fieldmaps
     registered to T1w via mutual information with atlas-based pre-alignment;
     a rigid-body matrix is provided per scan but the data remain in native
     space at 2.4 mm isotropic resolution.

  Slice timing correction is NOT part of ABCD minimal preprocessing, and is
  deliberately not applied here either.  This script used to open with an STC
  stage, but ABCD ships neither a SliceTiming sidecar field nor the NIfTI
  header slice fields, so the stage detected no timing and returned the input
  untouched on every run ever processed.  It was removed in full rather than
  left as a no-op guarding an AFNI binary (3dTshift) that is not even present
  in this image — see #119 for how that combination fails.  STC would have to
  be reinstated as a native-space step before this script; it cannot be applied
  after Stage 3 (MNI warp).

Deobliquing is intentionally omitted: the BOLD→T1w affine (from SynthMorph)
was computed against the original NIfTI header geometry.  The composite warp
precomputation and scipy coordinate building both use nibabel qform/sform-derived
affines to account for oblique geometry, so no explicit deoblique step is needed.

Stages:
  1. Extract 3D BOLD reference (mean of NSS frames)     (nibabel)
  2. Precompute composite displacement field            (ANTs: antsApplyTransforms)
  3. Warp unmasked BOLD → MNI (cubic B-spline)         (scipy: map_coordinates)
  4. Warp brain mask → MNI (nearest-neighbour)         (scipy: map_coordinates)
  5. Write the MNI BOLD masked, compressed once         (numpy + pigz)
     then read the result back against the warp       (fails the run on mismatch)
  6. Confound estimation

Masking is applied after warping rather than before to avoid ringing at the
brain boundary.  Applying a hard binary mask in native space creates a steep
edge that cubic B-spline interpolation, like any higher-order kernel, treats as
high-frequency content, producing over- and undershoot just inside/outside the
brain after warping.  Instead the unmasked BOLD is warped with cubic B-spline
(Stage 3), then the mask is warped separately with nearest-neighbour (Stage 4,
preserving binary values), and the writer zeroes non-brain voxels in MNI space
as it writes each frame.

Registration inputs (bold2t1w affine, t1w2mni affine + warp) are produced
upstream by bold_to_t1w.py and fst1w_to_mni.py respectively.
The brain mask is produced upstream by bold_to_t1w.py.

Inputs (via CLI args):
  --bold             Minimally preprocessed 4D BOLD .nii.gz (native space)
  --brainmask        Brain mask in native BOLD space (from bold_to_t1w.py)
  --mni-template     MNI152NLin2009cAsym reference NIfTI (for output grid)
  --bold2t1w-affine  BOLD/T1w rigid affine (.mat, from bold_to_t1w.py). Despite the
                     name, _read_itk_affine returns it as T1w_RAS → BOLD_RAS — ITK
                     stores pullbacks. antsApplyTransforms wants it as-is; numpy
                     callers must pick a direction deliberately.
  --t1w2mni-affine   T1w→MNI affine transform (.mat, from fst1w_to_mni.py)
  --t1w2mni-warp     T1w→MNI warp field (.nii.gz, from fst1w_to_mni.py)
  --outdir           Output directory
  --subj             Subject ID  (e.g. NDARABC123)
  --session          Session label (e.g. ses-00A)
  --run              Run label (e.g. run-01)
  --task             Task label (e.g. task-rest)
  --threads          CPU threads for ANTs (default: 8)
  --nss-frames       Number of non-steady-state frames at the start of the run
  --aseg             aseg.mgz from FastSurfer (for WM/CSF masks in aCompCor)
  --motion-file      ABCD 3dvolreg motion parameter TSV

--emit confounds runs Stage 1 and Stage 6 only and writes just the confounds TSV
(and the boldref, which Stage 6 reads for its grid). It is the confounds-only
re-run's path (images/afni/confounds_rerun.py): the published MNI BOLD is kept,
so the MNI template and the T1w→MNI pair are not needed and not read.

Outputs written to --outdir:
  <prefix>_desc-boldref.nii.gz                          steady-state mean reference volume
  <prefix>_space-MNI152NLin2009cAsym_brainmask.nii.gz  MNI-space brain mask
  <prefix>_space-MNI152NLin2009cAsym_bold.nii.gz       final masked MNI BOLD
  <prefix>_desc-confounds_timeseries.tsv                confound regressors

Exit codes:
  0   success — including a Stage 5b downgrade to volumetric-only
  66  a required input does not exist; nothing was computed (EXIT_MISSING_INPUT)
  1   anything else
"""

import argparse
import atexit
import contextlib
import gzip
import itertools
import json
import os
import re
import resource
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

# The confounds TSV's dvars_mean1000 column (images/shared/confounds_dvars.py,
# COPYed beside this file); the dvars-backfill pod adds it with the same code.
import confounds_dvars
import nibabel as nib
import numpy as np
import pandas as pd

# The IQMs and the FuncQC record (images/shared/func_iqm.py, COPYed beside this
# file). The underscore names are re-exported for tests that import them from here.
from func_iqm import (  # noqa: F401
    _gcor,
    _load_masked_timeseries,
    _outlier_fraction,
    _quality_index,
    compute_func_qc_summary,
    load_as,
)
from nibabel.spatialimages import SpatialImage

# The run's NSS count from its session's (images/shared/nss.py, COPYed beside this file).
from nss import describe as nss_describe
from nss import nss_for_run
from scipy import linalg as scipy_linalg
from scipy import sparse
from scipy.ndimage import binary_erosion, map_coordinates

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


# Seconds spent in each step finer than the stage timers, accumulated across the
# run and printed as one `[preproc] SUBSTAGES {...}` line at exit (log only: the
# QC JSON keeps its seven stage_timings_s, so no schema change). Keys are
# `<stage>.<step>`, plus `cmd:<program>` for every subprocess run() starts. In
# wave 1's re-run (2026-10-23) a run's stage timers summed to 254 s of a 314 s
# subprocess; these say where inside each stage the time goes.
SUBSTAGES: dict[str, float] = {}


@contextlib.contextmanager
def substage(name: str):
    """Add the block's wall time to SUBSTAGES[name] (accumulating)."""
    t0 = time.monotonic()
    try:
        yield
    finally:
        SUBSTAGES[name] = round(SUBSTAGES.get(name, 0.0) + time.monotonic() - t0, 2)


def print_substages() -> None:
    print(f"[preproc] SUBSTAGES {json.dumps(SUBSTAGES, sort_keys=True)}", flush=True)


def run(cmd: list[str], check: bool = True) -> subprocess.CompletedProcess:
    print(f"\n>>> {' '.join(str(c) for c in cmd)}", flush=True)
    with substage(f"cmd:{Path(str(cmd[0])).name}"):
        return subprocess.run([str(c) for c in cmd], check=check)


def _mem_gb() -> float:
    """Current cgroup RSS in GB (v2 then v1 then process RSS)."""
    for _p in ('/sys/fs/cgroup/memory.current', '/sys/fs/cgroup/memory/memory.usage_in_bytes'):
        try:
            return int(Path(_p).read_text()) / 2**30
        except (FileNotFoundError, ValueError):
            pass
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 2**20


@contextlib.contextmanager
def timed_stage(name: str, _timings: dict | None = None):
    t0 = time.monotonic()
    yield
    elapsed = time.monotonic() - t0
    print(f"  [timing] {name}: {elapsed:.1f}s ({elapsed / 60:.1f}m)", flush=True)
    if _timings is not None:
        _timings[name] = round(elapsed, 1)


# ---------------------------------------------------------------------------
# Stage 1: Extract 3D BOLD reference (steady-state temporal mean)
# ---------------------------------------------------------------------------

# Frames read per slice of the proxy. The mean covers every steady-state frame,
# and a pod can run several runs at once against a 6G limit, so it is
# accumulated in blocks rather than from one full-length float array.
_BOLD_REF_BLOCK = 32


def extract_bold_ref(bold: Path, outdir: Path, prefix: str, nss_frames: int) -> Path:
    """Compute the temporal mean of the steady-state frames as a 3D BOLD reference.

    This is the same image bold_to_t1w.py registers to (`build_reference`, the
    mean of frames `nss_frames` onward), so each run has one reference. It used
    to be the mean of the first `nss_frames` frames, on the premise that those
    carry extra T1 contrast. That holds only on some scanner software: on GE
    DV26+ and Siemens VE11 the NSS mean is T1-enhanced, while on GE DV25,
    Philips and Siemens XA30 the saved frames are already near steady state, so
    the same file was a different kind of image depending on the scanner (#858).

    Inside this script only the geometry is used: it is the -i input when
    precomputing the composite warp (a displacement field, so the intensities
    never reach it), and its affine and shape place the tissue masks in
    confound estimation and the ribbon sampling. The intensities matter only
    to downstream users of the published `desc-boldref`.
    """
    # nss_frames < 1 would include the transient the reference exists to skip,
    # and is not a value nss_volumes.csv holds (only 5, 8 and 16; an empty
    # --nss-frames fails in argparse). Refused rather than averaged, so a bad
    # table row stops here instead of shifting the published reference.
    if nss_frames < 1:
        raise ValueError(
            f'nss_frames={nss_frames} gives no frames to average for the BOLD '
            'reference; expected at least 1'
        )
    img = load_as(bold, SpatialImage)
    n_vols = img.shape[3] if len(img.shape) == 4 else 1
    # A run with no steady-state frame would make the mean all-NaN with only a
    # RuntimeWarning, and that reference is the geometry input for the
    # composite warp and the tissue-mask warping, so the NaNs would propagate
    # into derivatives rather than stop anything.
    if n_vols <= nss_frames:
        raise ValueError(
            f'nss_frames={nss_frames} leaves no steady-state frames to average for '
            f'the BOLD reference in a {n_vols}-volume run'
        )
    total = np.zeros(img.shape[:3], dtype=np.float64)
    for start in range(nss_frames, n_vols, _BOLD_REF_BLOCK):
        block = np.asarray(img.dataobj[..., start : start + _BOLD_REF_BLOCK], dtype=np.float64)
        total += block.sum(axis=-1)
    ref_data = (total / (n_vols - nss_frames)).astype(np.float32)
    ref_path = outdir / f"{prefix}_desc-boldref.nii.gz"
    nib.save(nib.Nifti1Image(ref_data, img.affine, img.header), str(ref_path))
    return ref_path


# ---------------------------------------------------------------------------
# Warp helpers (used by Stages 3, 4, and 6)
# ---------------------------------------------------------------------------


def _read_itk_affine(path: Path) -> np.ndarray:
    """Read an ANTs/ITK affine (.mat/.txt) and return a 4×4 RAS-to-RAS matrix.

    ITK stores affines as LPS-to-LPS: x_out = M @ x_in + t.
    Flipping x and y on both sides converts to RAS-to-RAS.
    """
    text = Path(path).read_text()
    m = re.search(r'Parameters:\s*([\d.\-e ]+)', text)
    if m is None:
        raise ValueError(f"No Parameters line in {path}")
    params = list(map(float, m.group(1).split()))
    if len(params) != 12:
        raise ValueError(f"Expected 12 parameters, got {len(params)} in {path}")
    M_lps = np.array(params[:9]).reshape(3, 3)
    t_lps = np.array(params[9:12])
    flip = np.diag([-1.0, -1.0, 1.0])  # RAS ↔ LPS
    mat = np.eye(4)
    mat[:3, :3] = flip @ M_lps @ flip
    mat[:3, 3] = flip @ t_lps
    return mat


def _build_warp_coords(
    composite_warp: Path, moving_affine: np.ndarray, mni_img: SpatialImage
) -> np.ndarray:
    """Load an ANTs composite displacement field and return moving-space voxel
    coordinates for each MNI output voxel as an array of shape (3, X, Y, Z).

    ANTs displacement fields store, for each reference-space voxel, the
    displacement from reference physical space to moving physical space in
    LPS mm (ITK convention).  Negating x and y converts to RAS.

    The returned coordinate array is suitable as the ``coordinates`` argument
    to scipy.ndimage.map_coordinates.
    """
    warp_img = load_as(composite_warp, SpatialImage)
    warp_data = np.asarray(warp_img.dataobj, dtype=np.float64)
    if warp_data.ndim == 5:
        warp_data = warp_data[:, :, :, 0, :]  # (X, Y, Z, 3)

    # LPS → RAS: negate x and y displacement components
    warp_data[..., 0] *= -1
    warp_data[..., 1] *= -1

    mni_shape = mni_img.shape[:3]
    mni_affine = mni_img.affine
    inv_mov_aff = np.linalg.inv(moving_affine)

    i, j, k = np.mgrid[: mni_shape[0], : mni_shape[1], : mni_shape[2]]
    n = i.size
    vox_hom = np.ones((4, n), dtype=np.float64)
    vox_hom[0] = i.ravel()
    vox_hom[1] = j.ravel()
    vox_hom[2] = k.ravel()
    del i, j, k

    mni_ras = (mni_affine @ vox_hom)[:3]  # (3, N)
    del vox_hom
    disp = warp_data.reshape(-1, 3).T  # (3, N), RAS mm

    mov_ras_hom = np.ones((4, n), dtype=np.float64)
    np.add(mni_ras, disp, out=mov_ras_hom[:3])  # avoids a ~0.17 GB intermediate
    del mni_ras, disp, warp_data  # disp is a view of warp_data; delete both together

    mov_vox = (inv_mov_aff @ mov_ras_hom)[:3]  # (3, N)
    del mov_ras_hom

    return mov_vox.reshape(3, *mni_shape)


# ---------------------------------------------------------------------------
# Stage 2: Precompute composite displacement field
# ---------------------------------------------------------------------------


def precompute_composite_warp(
    bold_ref: Path,
    mni_template: Path,
    bold2t1w_affine: Path,
    t1w2mni_affine: Path,
    t1w2mni_warp: Path,
    outdir: Path,
) -> Path:
    """Collapse the bold→T1w affine + T1w→MNI affine + T1w→MNI warp into a
    single displacement field.

    Evaluated once per run (fast 3D operation).  The resulting field is consumed
    by _build_warp_coords, which converts it to a scipy-ready voxel-coordinate
    array shared across all frames.

    The [output,1] flag tells ANTs to write a displacement field rather than
    a warped image.  Transform order (ANTs last-to-first):
      -t t1w2mni_warp    ← applied third
      -t t1w2mni_affine  ← applied second
      -t bold2t1w_affine ← applied first
    """
    composite = outdir / "composite_warp.nii.gz"
    run(
        [
            "antsApplyTransforms",
            "-d",
            "3",
            "-i",
            str(bold_ref),
            "-r",
            str(mni_template),
            "-o",
            f"[{composite},1]",
            "-t",
            str(t1w2mni_warp),
            "-t",
            str(t1w2mni_affine),
            "-t",
            str(bold2t1w_affine),
        ]
    )
    return composite


# ---------------------------------------------------------------------------
# Stage 3: Warp unmasked BOLD → MNI (scipy map_coordinates)
# ---------------------------------------------------------------------------


#: gzip level of the published MNI BOLD. zlib's default, what AFNI's 3dcalc
#: wrote until 2026-10-24: level 1 is 7% larger (376 vs 351 MiB on a 1.6 GB
#: run), ~4.5 TB over the cohort, for ~11 s a run saved once. pigz runs it in
#: parallel, so it costs ~31 s at 2 threads, not zlib's ~67 s.
PUBLISHED_GZIP_LEVEL = 6


@dataclass
class WarpedBold:
    """Stage 3's output before it is written: frames in a disk scratch file.

    `mean_map` is the warp's running temporal mean, the reference the read-back
    checks the published file against; `coords` is reused by Stage 4.
    """

    scratch_path: Path
    n_frames: int
    shape: tuple[int, ...]  # (x, y, z)
    header: "nib.Nifti1Header"
    coords: "np.ndarray | None"
    mean_map: np.ndarray


def apply_transforms(
    bold: Path, mni_template: Path, composite_warp: Path, outdir: Path, prefix: str, threads: int
) -> tuple[Path, np.ndarray | None, np.ndarray]:
    """Stage 3 on its own: warp, then write the UNMASKED MNI BOLD.

    Returns (unmasked MNI BOLD path, warp coords, temporal-mean map). The run
    itself no longer writes an unmasked file (main() masks while writing, see
    write_mni_bold); this composition stays for the writer tests and the
    quantisation control, which want Stage 3's output alone.
    """
    warped = warp_bold(bold, mni_template, composite_warp, outdir, prefix, threads)
    out = outdir / f"{prefix}_space-MNI152NLin2009cAsym_desc-unmasked_bold.nii.gz"
    return write_mni_bold(warped, out, threads), warped.coords, warped.mean_map


def warp_bold(
    bold: Path, mni_template: Path, composite_warp: Path, outdir: Path, prefix: str, threads: int
) -> WarpedBold:
    """Warp the unmasked 4D BOLD to MNI space using the precomputed composite
    displacement field, into a scratch file.

    The mean map comes from the float32 warp output in memory, never the file.
    This used to return an all-frame tSNR map for FuncQC too; tSNR is now a
    steady-state measure computed in func_iqm (#859).

    The BOLD is intentionally left unmasked at this stage so that interpolation
    does not encounter the steep native-space brain boundary, which would produce
    ringing artefacts along the cortical ribbon.  Masking is applied in MNI space
    afterwards (Stage 5) once interpolation is complete.

    The warp coordinate map (_build_warp_coords) is built once and shared across
    all threads.  Each thread calls scipy.ndimage.map_coordinates for one frame;
    scipy's C extension releases the GIL so threads achieve real CPU parallelism.

    The output is float32 (DT_FLOAT32), unscaled, exactly the warp's own values.
    This function used to write float16 bytes under datatype 512, which is
    DT_UINT16, so every reader (Stage 5's 3dcalc included) took the bit patterns
    for the intensities; then, until 2026-10-14, scaled int16 quantised to
    max|value| / 32767. The dtype is set through nibabel's header, never as a
    hand-set datatype code.

    The warp is two passes. Pass 1 writes each float32 frame into a disk scratch
    file (np.memmap); pass 2 copies the frames into the NIfTI in time order.
    Nothing holds the full 4D array in anonymous memory — the memmap's pages are
    file-backed and reclaimable — which keeps Stage 3 under the step's 6G limit.

    coords is returned to the caller so Stage 4 (warp_mask_to_mni) can reuse it
    without a second _build_warp_coords call (BOLD and brainmask share the same
    native-space affine).

    Peak RAM: bold_data (native float32) + coords (3 x N_mni float64) + the
    running-mean accumulator (N_mni float64). The scratch file costs disk
    (4 bytes x N_mni x n_frames), not RAM.
    """
    with substage("4d_warp.load_bold"):
        # NIfTI, not just any volume: out_hdr below is built from its header.
        mni_img = load_as(mni_template, nib.Nifti1Image)
        bold_img = load_as(bold, SpatialImage)
        n_frames = bold_img.shape[3]
        bold_data = np.asarray(bold_img.dataobj, dtype=np.float32)

    with substage("4d_warp.build_coords"):
        coords = _build_warp_coords(composite_warp, bold_img.affine, mni_img)

    mni_shape = mni_img.shape[:3]
    print(
        f"  Warping {n_frames} frames ({threads} threads, cubic B-spline) "
        f"| MNI {mni_shape} | mem: {_mem_gb():.2f} GB",
        flush=True,
    )

    # Time-first (n_frames, x, y, z) so each thread writes one contiguous frame
    # (scratch[t]). The time-last layout (x, y, z, n_frames) makes every frame
    # write touch one element per 4 KB page across the whole array — a scattered
    # page-fault storm with several concurrent threads.
    scratch_path = outdir / f"{prefix}_desc-warpscratch_bold.f32"
    scratch = np.memmap(scratch_path, dtype=np.float32, mode='w+', shape=(n_frames, *mni_shape))

    # Running temporal mean of the warped frames, for verify_mni_bold_readback.
    # It spans every frame, NSS included, because the read-back compares it with
    # the whole published file. It no longer feeds tSNR: that is a steady-state
    # measure now (#859), taken in func_iqm from the masked series.
    mean_acc = np.zeros(mni_shape, dtype=np.float64)
    wf_count = [0]
    max_abs = [0.0]
    wf_lock = threading.Lock()

    def _warp_frame(t: int) -> None:
        frame_f32 = map_coordinates(
            bold_data[..., t].astype(np.float64),
            coords,
            order=3,
            mode='constant',
            cval=0.0,
        ).astype(np.float32)
        scratch[t] = frame_f32  # one contiguous frame; no page-fault storm
        frame_max = float(np.abs(frame_f32).max())
        with wf_lock:
            max_abs[0] = max(max_abs[0], frame_max)
            wf_count[0] += 1
            mean_acc[:] += (frame_f32 - mean_acc) / wf_count[0]

    with substage("4d_warp.warp_frames"), ThreadPoolExecutor(max_workers=threads) as pool:
        list(pool.map(_warp_frame, range(n_frames)))

    # Kept for verify_mni_bold_readback: the one view of the warp's output that
    # never passes through the writer, so the file can be checked against it.
    mean_map = mean_acc.astype(np.float32)
    # Released by rebinding rather than `del`: these two are captured by the
    # _warp_frame closure above, and `del`ing a closed-over name makes pyflakes
    # (F821) treat every use inside the closure as unbound. Rebinding drops the
    # same reference at the same point, so the arrays are freed identically.
    bold_data = mean_acc = None  # type: ignore[assignment]

    # A NaN or inf anywhere is a broken warp; stop here rather than ship it.
    if not np.isfinite(max_abs[0]):
        raise ValueError(f"warped BOLD contains non-finite values ({prefix})")
    scratch.flush()
    scratch = None  # type: ignore[assignment]  # rebind, not `del`: closed over by _warp_frame

    out_hdr = mni_img.header.copy()
    out_hdr.set_data_dtype(np.float32)
    out_hdr.set_data_shape((*mni_shape, n_frames))
    # Explicit, never inherited: the template's own scl_slope/scl_inter are NaN.
    # 1/0 states "no scaling" outright.
    out_hdr.set_slope_inter(1.0, 0.0)
    out_hdr.set_data_offset(352)
    # pixdim[4] is the TR, and out_hdr is copied from the MNI *template* — a 3D
    # file whose pixdim[4] is a meaningless 1.0. Without this the output claims
    # a 1 s TR regardless of the sequence, which sails through any plausibility
    # check and silently rescales every frequency-domain analysis reading the
    # header (including the CIFTI -timestep, which is derived from this file).
    out_hdr.structarr['pixdim'][4] = float(bold_img.header.get_zooms()[3])

    return WarpedBold(
        scratch_path=scratch_path,
        n_frames=n_frames,
        shape=tuple(mni_shape),
        header=out_hdr,
        coords=coords,
        mean_map=mean_map,
    )


def write_mni_bold(
    warped: WarpedBold,
    out: Path,
    threads: int,
    mask: "np.ndarray | None" = None,
    level: int = PUBLISHED_GZIP_LEVEL,
) -> Path:
    """Write the warped frames as one gzipped NIfTI, masked if `mask` is given.

    The run compresses its MNI BOLD ONCE (2026-10-24). It used to gzip an
    unmasked intermediate here (pigz -1, 32 s a run), which Stage 5's 3dcalc
    then un-gzipped, multiplied by the mask and gzipped again single-threaded
    (48 s): two compressions and a decompression for one stored file. The mask
    multiply is now done per frame as the frames are written. It is `a*step(b)`
    exactly: a float32 multiply by 1.0 or 0.0, so values match 3dcalc's
    (negative zeros included), checked against a published 3dcalc file.

    Written by hand, one frame at a time, to avoid a full 4D transpose: scratch
    is (n_frames, x, y, z) C-order, and NIfTI wants each 3D volume x-fastest.
    This is now the only writer between the warp and the published file, so
    verify_mni_bold_readback is what vouches for it.
    """
    if not out.name.endswith(".nii.gz"):
        raise ValueError(f"{out.name}: write_mni_bold writes .nii.gz")
    scratch = np.memmap(
        warped.scratch_path, dtype=np.float32, mode="r", shape=(warped.n_frames, *warped.shape)
    )
    keep = None if mask is None else np.asarray(mask, dtype=bool).astype(np.float32)
    if keep is not None and keep.shape != warped.shape:
        raise ValueError(f"mask shape {keep.shape} does not match the warp's {warped.shape}")
    on_disk = np.dtype(np.float32).newbyteorder(warped.header.endianness)
    out_nii = out.with_name(out.name[: -len(".gz")])
    with substage("masking.write_nii" if keep is not None else "4d_warp.write_nii"):
        with open(str(out_nii), "wb") as _f:
            _f.write(bytes(np.array(warped.header.structarr).tobytes()))  # 348-byte header
            _f.write(b"\x00" * 4)  # pad to vox_offset=352
            for t in range(warped.n_frames):
                frame = np.asarray(scratch[t])
                if keep is not None:
                    frame = frame * keep
                # order='F' is what makes the bytes x-fastest. tobytes() defaults
                # to 'C' whatever the array's memory layout, so the
                # np.asfortranarray this line used to wrap was a no-op: on the
                # 97x115x97 grid, where x and z have the same length, every
                # reader saw the volume with x and z swapped.
                _f.write(frame.astype(on_disk).tobytes(order="F"))
    del scratch
    warped.scratch_path.unlink()

    # pigz writes {out_nii}.gz in place and removes the original; fall back to
    # gzip if pigz is not in PATH.
    if shutil.which("pigz"):
        run(["pigz", "-p", str(threads), f"-{level}", str(out_nii)])
    else:
        with (
            substage("masking.compress"),
            open(str(out_nii), "rb") as _src,
            gzip.open(str(out), "wb", compresslevel=level) as _dst,
        ):
            shutil.copyfileobj(_src, _dst)
        out_nii.unlink()
    return out


# ---------------------------------------------------------------------------
# Stage 4: Warp brain mask → MNI (scipy map_coordinates)
# ---------------------------------------------------------------------------


def warp_mask_to_mni(
    brainmask: Path,
    mni_template: Path,
    composite_warp: Path,
    outdir: Path,
    prefix: str,
    coords: "np.ndarray | None" = None,
) -> Path:
    """Warp the native-space brain mask to MNI space using nearest-neighbour
    interpolation (order=0) to preserve binary 0/1 values.

    The same composite warp used for the BOLD is applied here — the mask
    lives in native BOLD space, so the transform chain is identical.

    coords can be passed from apply_transforms (Stage 3) to avoid recomputing
    _build_warp_coords; the BOLD and brainmask share the same native-space affine.
    """
    mni_img = load_as(mni_template, SpatialImage)
    mask_img = load_as(brainmask, SpatialImage)
    mask_data = np.asarray(mask_img.dataobj, dtype=np.float32)

    if coords is None:
        coords = _build_warp_coords(composite_warp, mask_img.affine, mni_img)
    warped = map_coordinates(mask_data, coords, order=0, mode='constant', cval=0.0)

    out = outdir / f"{prefix}_space-MNI152NLin2009cAsym_brainmask.nii.gz"
    nib.save(
        nib.Nifti1Image((warped > 0.5).astype(np.uint8), mni_img.affine, mni_img.header), str(out)
    )
    return out


# ---------------------------------------------------------------------------
# Stage 5 read-back: check the published MNI BOLD against the warp
# ---------------------------------------------------------------------------

# Tolerance on the per-voxel temporal mean, as a fraction of the largest in-mask
# mean. The file is the warp's own float32 values, so only float32 summation
# order separates the two; 1e-3 is a wide margin. The defects this exists to
# catch moved values by their own magnitude or more.
READBACK_RTOL = 1e-3


class MNIBoldReadbackError(RuntimeError):
    """The published MNI BOLD does not hold the values the warp produced."""


def verify_mni_bold_readback(mni_bold: Path, mask_mni: Path, mean_map: np.ndarray) -> np.ndarray:
    """Fail the run if the published MNI BOLD does not read back as the warp.

    Returns the file's in-mask (n_voxels, n_frames) matrix it read, so the QC
    summary measures the same read instead of decompressing the file again.

    From 2026-05-25 to 2026-10-06 every MNI BOLD shipped corrupt. The Stage 3
    writer stored float16 bit patterns under DT_UINT16 and wrote its bytes in
    the wrong axis order, and nothing caught it for four months. Every QC field
    anyone read was either computed in memory (tsnr_median) or rank-based
    enough to survive (aqi). See
    docs-internal/investigations/2026-10-06-mni-bold-float16-corruption-handoff.md.

    This compares the in-mask temporal mean of the file as nibabel reads it,
    which is what every consumer sees, against `mean_map`, which apply_transforms
    accumulated from the float32 warp output and which never touched the writer.
    Any defect between the warp and the published file fails this: dtype,
    scaling, byte order, axis order, the masking step. It does not check the
    warp itself (registration has its own gates); it checks that the file is
    the warp.

    Raises rather than warns. A mismatch means the derivative is wrong by
    construction, and a non-zero exit is what keeps the driver from shipping it.
    It is also deterministic, so the step's retryStrategy (64/75/143) leaves it
    alone.
    """
    mask = np.asanyarray(load_as(mask_mni, SpatialImage).dataobj) > 0
    shape = load_as(mni_bold, SpatialImage).shape[:3]
    if shape != mean_map.shape or shape != mask.shape:
        raise MNIBoldReadbackError(
            f"{mni_bold.name}: spatial shape {shape} does not match the warp's "
            f"{mean_map.shape} / mask {mask.shape}"
        )
    if not mask.any():
        raise MNIBoldReadbackError(f"{mask_mni.name}: empty mask, nothing to verify")

    in_mask = _load_masked_timeseries(mni_bold, mask_mni)
    got = in_mask.mean(axis=1, dtype=np.float64)
    want = mean_map[mask].astype(np.float64)
    err = np.abs(got - want)
    tol = READBACK_RTOL * float(np.abs(want).max())
    r = float(np.corrcoef(got, want)[0, 1]) if got.std() > 0 and want.std() > 0 else float("nan")
    summary = (
        f"max |file - warp| = {err.max():.4g}, median {np.median(err):.4g}, "
        f"tolerance {tol:.4g}, r = {r:.6f}, over {mask.sum()} in-mask voxels"
    )
    if not np.all(err <= tol):
        raise MNIBoldReadbackError(
            f"{mni_bold.name} does not read back as the warp produced it: {summary}. "
            f"{np.count_nonzero(err > tol)} voxels out of tolerance. Suspect the "
            "writer (write_mni_bold: datatype, scl_slope, byte or axis order, the "
            "mask multiply) before suspecting the data."
        )
    print(f"  read-back OK: {summary}", flush=True)
    return in_mask


# ---------------------------------------------------------------------------
# Stage 5b: Grayordinate extraction (cortical surface + subcortical volume)
# ---------------------------------------------------------------------------

# The 19 standard CIFTI subcortical structures, keyed by their FreeSurfer aseg
# label. Structure *names* are the CIFTI vocabulary wb_command expects; the
# integer keys are what we write into the label volume, and the sidecar list
# lets Stage 2 turn it into a proper label volume via -volume-label-import.
CIFTI_SUBCORTICAL: dict[int, str] = {
    26: "ACCUMBENS_LEFT",
    58: "ACCUMBENS_RIGHT",
    18: "AMYGDALA_LEFT",
    54: "AMYGDALA_RIGHT",
    16: "BRAIN_STEM",
    11: "CAUDATE_LEFT",
    50: "CAUDATE_RIGHT",
    8: "CEREBELLUM_LEFT",
    47: "CEREBELLUM_RIGHT",
    28: "DIENCEPHALON_VENTRAL_LEFT",
    60: "DIENCEPHALON_VENTRAL_RIGHT",
    17: "HIPPOCAMPUS_LEFT",
    53: "HIPPOCAMPUS_RIGHT",
    13: "PALLIDUM_LEFT",
    52: "PALLIDUM_RIGHT",
    12: "PUTAMEN_LEFT",
    51: "PUTAMEN_RIGHT",
    10: "THALAMUS_LEFT",
    49: "THALAMUS_RIGHT",
}


def _tkr_to_scanner_ras(img: "nib.freesurfer.mghformat.MGHImage") -> np.ndarray:
    """Return the 4×4 taking FreeSurfer surface (tkr) RAS to scanner RAS.

    FreeSurfer surface vertices are stored in the *tkrRAS* frame of the
    conformed volume, whose origin is the volume centre — not the scanner
    origin the volume's affine describes. Sampling a surface against any
    image without this conversion silently lands the mesh tens of mm off.
    """
    return img.header.get_vox2ras() @ np.linalg.inv(img.header.get_vox2ras_tkr())


# ---------------------------------------------------------------------------
# bold2t1w direction
#
# _read_itk_affine returns the rigid transform as T1w_RAS → BOLD_RAS — ITK
# stores pullbacks, and the `bold2t1w` filename describes the registration, not
# the matrix. The pipeline traverses it both ways, so the two directions live
# here side by side rather than as a comment at each use: a comment cannot be
# tested, and four agreeing comments are what hid this being backwards until
# 2026-07-23. test_bold2t1w_direction.py composes these two and asserts the
# registration cancels, which fails if either one flips.
# ---------------------------------------------------------------------------


def _tkr_ras_to_bold_vox(
    t1w2bold_ras: np.ndarray,
    aseg_img: "nib.freesurfer.mghformat.MGHImage",
    bold_ref_affine: np.ndarray,
) -> np.ndarray:
    """4×4 taking FreeSurfer surface (tkr) RAS to BOLD voxel indices.

    Travels *with* the matrix (T1w out to BOLD), so it is applied as-is.
    """
    return np.linalg.inv(bold_ref_affine) @ t1w2bold_ras @ _tkr_to_scanner_ras(aseg_img)


def _bold_vox_to_aseg_vox(
    t1w2bold_ras: np.ndarray,
    aseg_affine: np.ndarray,
    bold_ref_affine: np.ndarray,
) -> np.ndarray:
    """4×4 taking BOLD voxel indices to aseg (conformed-T1w) voxel indices.

    Travels *against* the matrix (BOLD back to T1w), so it inverts it.
    """
    return np.linalg.inv(aseg_affine) @ np.linalg.inv(t1w2bold_ras) @ bold_ref_affine


def _ribbon_weights(coords: np.ndarray, shape: tuple, n_depths: int) -> "sparse.csr_matrix":
    """Sparse trilinear weights taking a flattened volume to per-vertex means.

    `coords` is (3, n_depths * n_vert) BOLD voxel coordinates, depth-major as
    sample_cortical_ribbon builds them. Row v of the result, dotted with a
    volume flattened in Fortran order, equals the mean over vertex v's depths
    of map_coordinates(order=1, mode="constant", cval=0.0): a point outside
    [0, n-1] on any axis reads exactly 0 there (checked against scipy 1.17)
    and still counts in the mean, so it contributes no entry here.

    The weights depend only on the geometry, never on the frame, so building
    them once replaces recomputing them inside map_coordinates every frame.
    """
    dims = np.asarray(shape[:3], dtype=np.int64)
    n_vert = coords.shape[1] // n_depths
    inside = np.all((coords >= 0) & (coords <= (dims - 1)[:, None]), axis=0)
    crd = coords[:, inside]
    vert = np.flatnonzero(inside) % n_vert
    base = np.floor(crd).astype(np.int64)
    frac = crd - base

    rows, cols, vals = [], [], []
    for corner in itertools.product((0, 1), repeat=3):
        step = np.array(corner)[:, None]
        # A point exactly on the far edge has frac 0 there, so its +1 corner
        # carries no weight; clamping keeps that corner's index in range.
        idx = np.minimum(base + step, (dims - 1)[:, None])
        w = np.prod(np.where(step == 1, frac, 1.0 - frac), axis=0)
        keep = w > 0
        rows.append(vert[keep])
        cols.append(np.ravel_multi_index(tuple(idx[:, keep]), tuple(dims), order="F"))
        vals.append(w[keep] / n_depths)
    # Duplicates (depths sharing a voxel) are summed in float64 by the CSR
    # conversion, then stored float32 to match the BOLD.
    w = sparse.csr_matrix(
        (np.concatenate(vals), (np.concatenate(rows), np.concatenate(cols))),
        shape=(n_vert, int(np.prod(dims))),
    )
    return w.astype(np.float32)


def sample_cortical_ribbon(
    bold: Path,
    bold_ref: Path,
    aseg: Path,
    surf_dir: Path,
    bold2t1w_affine: Path,
    n_depths: int = 5,
    threads: int = 1,
) -> dict[str, np.ndarray]:
    """Sample the native BOLD onto each hemisphere's cortical ribbon.

    For every vertex, `n_depths` points are placed between the white and pial
    surfaces and the BOLD is trilinearly interpolated at each, then averaged.
    Depths are drawn strictly inside the ribbon (endpoints excluded) so that
    samples do not sit exactly on the white or pial boundary, where partial
    volume with WM or CSF is worst.

    Sampling reads the *native* BOLD rather than the MNI output: the surfaces
    already live in the conformed-T1w frame the bold2t1w transform targets, so
    this is a single interpolation from the source data instead of a second
    resampling of data already warped to MNI.

    Returns {"L": ts, "R": ts}, each (n_vert, n_frames) float32. The caller
    writes them with write_ribbon_gifti and measures them for QC while they
    are still in memory.
    """
    aseg_img = load_as(aseg, nib.MGHImage)  # the tkr frame needs MGH's header
    bold_img = load_as(bold, SpatialImage)
    bold_ref_img = load_as(bold_ref, SpatialImage)
    n_frames = bold_img.shape[3]

    # tkrRAS → scanner RAS → BOLD RAS → BOLD voxel.
    M = _tkr_ras_to_bold_vox(_read_itk_affine(bold2t1w_affine), aseg_img, bold_ref_img.affine)

    fractions = np.linspace(0.0, 1.0, n_depths + 2)[1:-1]

    coords: dict[str, np.ndarray] = {}
    n_vert: dict[str, int] = {}
    for hemi, fs_hemi in (("L", "lh"), ("R", "rh")):
        white, _ = nib.freesurfer.read_geometry(str(surf_dir / f"{fs_hemi}.white"))
        pial, _ = nib.freesurfer.read_geometry(str(surf_dir / f"{fs_hemi}.pial"))
        if white.shape != pial.shape:
            raise ValueError(
                f"{fs_hemi}: white/pial vertex counts differ ({white.shape[0]} vs {pial.shape[0]})"
            )
        n_vert[hemi] = white.shape[0]

        # (n_depths, n_vert, 3) sample points in tkrRAS, then to BOLD voxels.
        pts = np.stack([white + f * (pial - white) for f in fractions])
        hom = np.ones((4, pts.shape[0] * pts.shape[1]), dtype=np.float64)
        hom[:3] = pts.reshape(-1, 3).T
        coords[hemi] = (M @ hom)[:3]
        del pts, hom
        print(f"  {hemi}: {n_vert[hemi]} vertices × {n_depths} depths", flush=True)

    # Both hemispheres in one matrix, restricted to the voxels the ribbon
    # touches, so the BOLD is gathered once and multiplied once.
    with substage("grayordinates.ribbon_weights"):
        weights = sparse.vstack(
            [_ribbon_weights(coords[h], bold_img.shape, n_depths) for h in coords], format="csr"
        )
        # bincount, not np.unique: linear in the voxel count rather than a
        # sort of every stored weight.
        used = np.flatnonzero(np.bincount(weights.indices, minlength=weights.shape[1]))
        weights = weights[:, used]
    coords = None  # type: ignore[assignment]

    # Read the 4D array in one pass rather than frame by frame. nibabel's
    # ArrayProxy only does true random access into a .nii.gz when indexed_gzip
    # is installed, which it is not here; without it every dataobj[..., t]
    # opens a fresh handle and inflates the stream from byte zero to reach
    # frame t. That is O(n^2) over a run: measured on a 383-frame rest BOLD,
    # per-frame reads cost ~820 s against 5.3 s for one bulk read, and
    # accounted for essentially all of this stage's runtime.
    #
    # The cost is 0.69 GB resident for a 383-frame run. Should indexed_gzip
    # ever land in the image, revisit this — random access would then be cheap
    # and streaming would bound memory for free.
    with substage("grayordinates.load_native_bold"):
        bold_data = np.asarray(bold_img.dataobj, dtype=np.float32)

    # Per-frame map_coordinates rebuilt every point's weights 383 times a run,
    # 26 s of the median run in 03-04 (2026-10-25). One sparse product does the
    # same arithmetic once: about 10x faster on a synthetic 150k-vertex ribbon,
    # equal to it within float32 summation order (~5e-7 relative).
    #
    # The product threads by vertex rows: scipy's sparse kernels release the
    # GIL, and each worker writes its own rows of `ts`, so the writes are
    # disjoint and the result does not depend on the thread count.
    with substage("grayordinates.sample_ribbon"):
        voxels = bold_data[np.unravel_index(used, bold_data.shape[:3], order="F")]
        bold_data = None  # type: ignore[assignment]
        ts = np.empty((weights.shape[0], n_frames), dtype=np.float32)
        bounds = np.linspace(0, weights.shape[0], max(1, min(threads, weights.shape[0])) + 1)
        spans = [(int(a), int(b)) for a, b in itertools.pairwise(bounds.round())]

        def _rows(span: tuple[int, int]) -> None:
            a, b = span
            ts[a:b] = weights[a:b] @ voxels

        with ThreadPoolExecutor(max_workers=len(spans)) as pool:
            list(pool.map(_rows, spans))
    # Rebind, not `del` — closed over by _rows (F821); see the note in
    # apply_transforms.
    weights = voxels = None  # type: ignore[assignment]

    out: dict[str, np.ndarray] = {}
    start = 0
    for hemi in ("L", "R"):
        out[hemi] = ts[start : start + n_vert[hemi]]
        start += n_vert[hemi]
    return out


def write_ribbon_gifti(
    surf_ts: dict[str, np.ndarray], outdir: Path, prefix: str
) -> dict[str, Path]:
    """Write sample_cortical_ribbon's timeseries as per-hemisphere `.func.gii`.

    Returns {"L": path, "R": path}.
    """
    out: dict[str, Path] = {}
    for hemi, ts in surf_ts.items():
        n_frames = ts.shape[1]
        gii = nib.gifti.GiftiImage(
            meta=nib.gifti.GiftiMetaData(
                {
                    "AnatomicalStructurePrimary": ("CortexLeft" if hemi == "L" else "CortexRight"),
                }
            ),
            darrays=[
                nib.gifti.GiftiDataArray(
                    data=ts[:, t],
                    intent="NIFTI_INTENT_TIME_SERIES",
                    datatype="NIFTI_TYPE_FLOAT32",
                    # Gzip, NOT plain base64, although gzip costs ~28 s a run for a
                    # 15% smaller file. wb_command's Base64Binary reader overruns
                    # its buffer when an array's byte length is 8 mod 16 (a vertex
                    # count of 2 mod 4), and on some of those it aborts with
                    # `double free or corruption (!prev)`. #884 switched to plain
                    # base64 and surface-resample then failed on 618 of the 2,000
                    # func-reprocess-03-04 subjects. Gzip is the path every wave
                    # before that read. tests/images/afni pins this.
                    encoding="GZipBase64Binary",
                )
                for t in range(n_frames)
            ],
        )
        path = outdir / f"{prefix}_hemi-{hemi}_space-fsnative_bold.func.gii"
        with substage("grayordinates.write_gifti"):
            nib.save(gii, path)
        out[hemi] = path
        print(f"  wrote {path.name}", flush=True)
    return out


def extract_subcortical(
    mni_bold: Path,
    aseg: Path,
    mni_template: Path,
    t1w2mni_affine: Path,
    t1w2mni_warp: Path,
    outdir: Path,
    prefix: str,
    masked_ts: "np.ndarray | None" = None,
    mask_mni: "Path | None" = None,
) -> tuple[Path, Path, Path]:
    """Build the CIFTI subcortical block on the MNI BOLD's own grid.

    The aseg is warped from conformed-T1w space to MNI with nearest-neighbour
    interpolation, restricted to the 19 standard CIFTI structures, and used to
    mask the MNI BOLD. Because the BOLD is *already* on that grid this is pure
    indexing — no second interpolation of the timeseries.

    `masked_ts` and `mask_mni` are Stage 5's read-back of the file (the
    (n_voxels, n_frames) matrix verify_mni_bold_readback returns) and the mask
    it was read under. Given both, the block is filled from that matrix instead
    of decompressing the ~1.7 GB file again: the file is zero outside the mask,
    so the values are the same. The grayordinate short path has no read-back
    and passes neither.

    Volume space is MNI152NLin2009cAsym, matching the rest of the pipeline
    rather than the MNI152NLin6Asym grid standard 91282-grayordinate files use;
    see the openspec change `add-surface-func-processing` Decision 2a.

    Returns (bold_path, label_path, label_list_path).
    """
    aseg_mni = outdir / f"{prefix}_desc-asegMNI_dseg.nii.gz"
    run(
        [
            "antsApplyTransforms",
            "-d",
            "3",
            "-i",
            str(aseg),
            "-r",
            str(mni_template),
            "-o",
            str(aseg_mni),
            "-n",
            "NearestNeighbor",
            "-t",
            str(t1w2mni_warp),
            "-t",
            str(t1w2mni_affine),
        ]
    )

    bold_img = load_as(mni_bold, SpatialImage)
    lab_src = np.round(load_as(aseg_mni, SpatialImage).get_fdata()).astype(np.int32)

    labels = np.zeros(lab_src.shape, dtype=np.int16)
    present: dict[int, str] = {}
    for key, (aseg_val, name) in enumerate(sorted(CIFTI_SUBCORTICAL.items()), start=1):
        hit = lab_src == aseg_val
        if hit.any():
            labels[hit] = key
            present[key] = name
        else:
            print(f"  WARNING: no voxels for {name} (aseg {aseg_val})", flush=True)
    del lab_src

    mask = labels > 0
    n_vox = int(mask.sum())
    if n_vox == 0:
        raise ValueError("no subcortical voxels survived the aseg warp")

    if masked_ts is not None and mask_mni is not None:
        brain = np.asanyarray(load_as(mask_mni, SpatialImage).dataobj) > 0
        if masked_ts.shape != (int(brain.sum()), bold_img.shape[3]):
            raise ValueError(
                f"read-back matrix {masked_ts.shape} does not fit {mask_mni.name} "
                f"({int(brain.sum())} voxels) x {bold_img.shape[3]} frames"
            )
        # Row r of masked_ts is the r-th mask voxel in C order (boolean
        # indexing order), so a C-order running count maps voxel to row.
        row = np.cumsum(brain.ravel()) - 1
        keep = mask & brain
        data = np.zeros(bold_img.shape, dtype=np.float32)
        data[keep] = masked_ts[row[keep.ravel()]]
        del brain, row, keep
    else:
        with substage("grayordinates.load_mni_bold"):
            data = bold_img.get_fdata(dtype=np.float32)
        data[~mask] = 0.0
    bold_out = outdir / f"{prefix}_space-MNI152NLin2009cAsym_desc-subcort_bold.nii.gz"
    with substage("grayordinates.write_subcort"):
        nib.save(nib.Nifti1Image(data, bold_img.affine, bold_img.header), bold_out)
    del data

    label_out = outdir / f"{prefix}_space-MNI152NLin2009cAsym_desc-subcort_dseg.nii.gz"
    nib.save(nib.Nifti1Image(labels, bold_img.affine), label_out)

    # wb_command -volume-label-import format: name line, then "key R G B A".
    # Colours are irrelevant to the dtseries but the importer requires them.
    list_out = outdir / f"{prefix}_desc-subcort_labellist.txt"
    list_out.write_text(
        "".join(f"{name}\n{key} 0 0 0 255\n" for key, name in sorted(present.items()))
    )

    aseg_mni.unlink()  # intermediate only; the label volume supersedes it
    print(f"  {n_vox} subcortical voxels across {len(present)} structures", flush=True)
    return bold_out, label_out, list_out


# ---------------------------------------------------------------------------
# Stage 6: Confound estimation
# ---------------------------------------------------------------------------


def _pad_nss(comps: np.ndarray, nss_frames: int) -> np.ndarray:
    """Zero-fill component rows for the excluded non-steady-state frames.

    CompCor is fitted on the steady-state frames only, so a component series is
    `n_frames - nss_frames` long and has to be restored to full length before it
    can sit in the confounds table next to the per-frame regressors.

    Zero rather than NaN, matching fMRIPrep: its confounds table carries `0.0`
    in every `t_comp_cor_*` and `a_comp_cor_*` column on a row where
    `non_steady_state_outlier00` is 1, and reserves `n/a` for the differenced
    columns (dvars, framewise_displacement) whose first frame is undefined. A
    zero also keeps the column usable as a GLM regressor without the caller
    having to impute, which NaN would not.
    """
    if nss_frames <= 0:
        return comps
    return np.vstack([np.zeros((nss_frames, comps.shape[1]), dtype=comps.dtype), comps])


# --- CompCor and the cosine basis, as nipype computes them (fMRIPrep) --------
#
# Reimplemented from nipype.algorithms.confounds (Apache-2.0; _cosine_drift and
# _full_rank there are from nipy 0.4.1, BSD), which is what fMRIPrep's
# init_bold_confs_wf runs: ACompCor/TCompCor with pre_filter='cosine',
# high_pass_cutoff=128, variance_threshold=0.5, percentile_threshold=0.02 and
# ignore_initial_volumes = the dummy scans. The functions keep nipype's names
# and steps so the two can be read side by side, and
# tests/images/afni/test_compcor_nipype_parity.py holds them to a verbatim copy
# of nipype's code. Until 2026-10-27 this stage demeaned only, did not
# variance-normalise, ranked tCompCor voxels on raw SD and built the cosines
# over every frame, NSS included; each of those departed from the method.

#: Period (s) of nipype's cosine high-pass, high_pass_cutoff's default.
HIGH_PASS_PERIOD_S = 128.0
#: fMRIPrep's variance_threshold for both CompCor decompositions.
COMPCOR_VARIANCE_THRESHOLD = 0.5
#: TCompCor's percentile_threshold: the top 2% of brain voxels by tSTD.
TCOMPCOR_PERCENTILE = 0.02


def _cosine_drift(period_cut: float, frametimes: np.ndarray) -> np.ndarray:
    """nipype's DCT-II drift matrix: `order - 1` cosines, then a constant column."""
    len_tim = len(frametimes)
    n_times = np.arange(len_tim)
    hfcut = 1.0 / period_cut
    dt = frametimes[1] - frametimes[0]
    order = max(int(np.floor(2 * len_tim * hfcut * dt)), 1)
    cdrift = np.zeros((len_tim, order))
    nfct = np.sqrt(2.0 / len_tim)
    for k in range(1, order):
        cdrift[:, k - 1] = nfct * np.cos((np.pi / len_tim) * (n_times + 0.5) * k)
    cdrift[:, order - 1] = 1.0
    return cdrift


def _full_rank(X: np.ndarray, cmax: float = 1e15) -> np.ndarray:
    """nipype's regularisation of an ill-conditioned design (a no-op for a DCT basis)."""
    U, s, V = np.linalg.svd(X, full_matrices=False)
    smax, smin = s.max(), s.min()
    if smax / smin < cmax:
        return X
    lda = (smax - cmax * smin) / (cmax - 1)
    return np.dot(U, np.dot(np.diag(s + lda), V))


def _cosine_filter(data: np.ndarray, timestep: float) -> tuple[np.ndarray, np.ndarray]:
    """High-pass `data` (voxels x time) with the cosine basis, mean included.

    Returns (residuals, the non-constant cosine regressors), as nipype's
    cosine_filter does with remove_mean=True.
    """
    timepoints = data.shape[-1]
    frametimes = timestep * np.arange(timepoints)
    X = _full_rank(_cosine_drift(HIGH_PASS_PERIOD_S, frametimes))
    basis = X[:, :-1] if X.shape[1] > 1 else np.zeros((timepoints, 0))
    betas = np.linalg.lstsq(X, data.T, rcond=None)[0]
    return data - X.dot(betas).T, basis


def _regress_poly(degree: int, data: np.ndarray) -> np.ndarray:
    """`data` (voxels x time) with a Legendre polynomial of `degree` and the mean removed."""
    timepoints = data.shape[-1]
    X = np.ones((timepoints, 1))
    for i in range(degree):
        legendre = np.polynomial.legendre.Legendre.basis(i + 1)
        X = np.hstack((X, legendre(np.linspace(-1, 1, timepoints))[:, np.newaxis]))
    betas = np.linalg.pinv(X).dot(data.T)
    return data - X.dot(betas).T


def _tstd(M: np.ndarray, bad: float, axis: int = 0) -> np.ndarray:
    """nipype's _compute_tSTD: standard deviation with zero and NaN replaced by `bad`."""
    std = np.std(M, axis=axis)
    std[std == 0] = bad
    std[np.isnan(std)] = bad
    return std


def _noise_components(
    voxel_timecourses: np.ndarray, timestep: float
) -> tuple[np.ndarray, np.ndarray]:
    """One mask's CompCor, as nipype's compute_noise_components (pre_filter='cosine').

    `voxel_timecourses` is (voxels x steady-state frames). Returns (components,
    cumulative explained variance): the leading left singular vectors of the
    cosine-filtered, variance-normalised data, as many as it takes to explain
    COMPCOR_VARIANCE_THRESHOLD of the variance.
    """
    voxel_timecourses = voxel_timecourses.astype(np.float64, copy=True)
    voxel_timecourses[np.isnan(np.sum(voxel_timecourses, axis=1)), :] = 0
    filtered, _ = _cosine_filter(voxel_timecourses, timestep)
    M = filtered.T
    M = M / _tstd(M, 1.0)
    try:
        u, s, _ = np.linalg.svd(M, full_matrices=False)
    except np.linalg.LinAlgError:
        # nipype's fallback_svd: the slower but more robust LAPACK driver.
        u, s, _ = scipy_linalg.svd(M, full_matrices=False, lapack_driver="gesvd")
    explained = (s**2) / np.sum(s**2)
    cumulative = np.cumsum(explained)
    n = int(np.searchsorted(cumulative, COMPCOR_VARIANCE_THRESHOLD) + 1)
    return u[:, :n], cumulative


def _tcompcor_voxels(brain_timecourses: np.ndarray) -> np.ndarray:
    """TCompCor's noise ROI within the brain mask, as nipype's _process_masks.

    `brain_timecourses` is (voxels x steady-state frames). A quadratic detrend,
    then the voxels at or above the (1 - TCOMPCOR_PERCENTILE) percentile of tSTD.
    """
    detrended = _regress_poly(2, brain_timecourses.astype(np.float64))
    tstd = _tstd(detrended, 0, axis=-1)
    threshold = np.percentile(tstd, np.round(100.0 * (1.0 - TCOMPCOR_PERCENTILE)).astype(int))
    return tstd >= threshold


def _write_confounds(confounds: pd.DataFrame, out_tsv: Path) -> int:
    """Write the confounds table with `dvars_mean1000` added; returns the column count.

    The column is computed from the serialised table, not from the arrays in
    memory: `global_signal` is float32 here and is written in its own short form,
    so the mean of the arrays and the mean of the TSV's text differ in the last
    digits. confounds_dvars.add_column reads the text, which is what the
    dvars-backfill pod reads too, so a TSV written here and one backfilled later
    carry the same bytes (confounds_dvars says why the column exists and how it
    relates to fMRIPrep's median-scaled `dvars`). The other columns' bytes are
    exactly what `to_csv` wrote before the column existed.

    A mean global signal that is not positive and finite leaves the column n/a
    with a warning rather than failing the run: the column is descriptive, and no
    cloudpipe stage computes from it (first-level selects its motion columns by
    name).
    """
    text = confounds.to_csv(sep='\t', index=False, na_rep='n/a', lineterminator='\n')
    text, mean = confounds_dvars.add_column(text)
    print(
        f"  DVARS: run mean global signal {mean:.6g} (the dvars_mean1000 denominator)", flush=True
    )
    if not (np.isfinite(mean) and mean > 0):
        print(f"  WARNING: mean global signal is {mean}; dvars_mean1000 left n/a", flush=True)
    out_tsv.write_bytes(text.encode())
    return confounds.shape[1] + 1


def compute_confounds(
    bold: Path,
    brainmask: Path,
    aseg: Path,
    bold2t1w_affine: Path,
    motion_file: Path,
    outdir: Path,
    prefix: str,
    bold_ref: Path,
    nss_frames: int,
) -> Path:
    """
    Estimate confound regressors and write a BIDS-style TSV.

    Confounds produced:
      - Motion parameters (pass-through from ABCD 3dvolreg, columns:
        rot_z/x/y in degrees, trans_z/x/y in mm)
      - Motion parameter derivatives (first temporal difference; NaN frame 0)
      - Motion parameter powers (squares)
      - Motion parameter derivative powers (squares of derivatives)
      - Framewise displacement (FD) derived from motion parameters,
        converting rotations to mm assuming a 50 mm head radius
      - DVARS (RMS of temporal derivative of masked BOLD signal), in the
        input BOLD's own intensity units (`dvars`), and the same series scaled
        to a run mean brain intensity of 1000 (`dvars_mean1000`, see
        _write_confounds and images/shared/confounds_dvars.py)
      - Global signal (mean over brain mask)
      - aCompCor: components from eroded WM and CSF masks derived from
        FastSurfer aseg.mgz, warped to BOLD native space via the inverse of
        the bold2t1w affine transform, each decomposed as nipype's ACompCor
        does for fMRIPrep: cosine high-pass, per-voxel variance normalisation,
        SVD, and as many components as explain 50% of the variance
      - tCompCor: the same decomposition over the top 2% of brain voxels by
        temporal SD after a quadratic detrend (nipype's TCompCor)

    The decompositions are nipype's (see _noise_components and the note above
    it), held to a verbatim copy of nipype's code by a parity test. Our masks
    are not fMRIPrep's: fMRIPrep builds WM/CSF/combined masks from FAST
    probability maps, this uses the aseg labels.

    Both CompCor decompositions EXCLUDE the non-steady-state frames (#643).
    The T1-saturation transient in the first 8-16 frames is the largest
    variance source in many voxels, so including it biased tCompCor's
    98th-percentile voxel ranking toward whichever voxels saturate hardest and
    pulled the leading components of both decompositions toward the transient
    instead of physiological noise. Only the frames from nss_frames onward feed
    the SD ranking, the voxelwise demean and the PCA fits; the component columns
    are then zero-filled on the NSS rows (see _pad_nss). This matches
    fMRIPrep's ignore_initial_volumes behaviour, which matters because the
    aCompCor subspace is an endpoint of the equivalence benchmark.

    ABCD ships 5, 8 or 16 NSS frames per run (tools/nss_volumes.csv: 25262 runs
    at 8, 6446 at 16, 2202 at 5 — the 5s are GE DV25). Mostly above the
    zero-to-five fMRIPrep documents as typical, so the excluded fraction here is
    larger than in most fMRIPrep runs. Do not quote "8 or 16": the 5s are a
    tenth of the GE data.
      - Cosine (DCT) regressors: nipype's discrete cosine basis for high-pass
        filtering at 1/128 Hz, over the steady-state frames and zero on the NSS
        rows; max(floor(2·(T−nss)·TR/128), 1) − 1 columns
      - Non-steady-state outlier indicators: one binary column per NSS frame
        (non_steady_state_outlier_00 … _NN), for explicit GLM exclusion

    WM mask is eroded by 1 voxel before warping to reduce partial-volume
    contamination from grey matter at the tissue boundary.

    The first frame of FD, both DVARS columns, and motion derivatives is set to n/a.

    Output: {outdir}/{prefix}_desc-confounds_timeseries.tsv
    """

    # --- Motion parameters, derivatives, powers, and FD ---
    motion = pd.read_csv(motion_file, sep='\t')
    mp_cols = ['rot_z', 'rot_x', 'rot_y', 'trans_z', 'trans_x', 'trans_y']
    mp = motion[mp_cols].values  # (T, 6)
    mp_deriv = np.vstack([np.full((1, 6), np.nan), np.diff(mp, axis=0)])  # (T, 6)
    mp_power = mp**2  # (T, 6)
    mp_d_pow = mp_deriv**2  # (T, 6)

    rot_mm = mp[:, :3] * (np.pi / 180.0) * 50.0
    trans_mm = mp[:, 3:]
    fd_raw = np.abs(np.diff(np.hstack([rot_mm, trans_mm]), axis=0)).sum(axis=1)
    fd = np.concatenate([[np.nan], fd_raw])

    # --- Load BOLD metadata and brain mask ---
    bold_img = load_as(bold, SpatialImage)
    n_frames = bold_img.shape[3]
    tr = float(bold_img.header.get_zooms()[3])
    mask_data = load_as(brainmask, SpatialImage).get_fdata() > 0

    # Frames that feed the CompCor decompositions (#643). Guarded rather than
    # clamped: nss_frames comes from tools/nss_volumes.csv keyed by run, so a
    # count at or past the end of the series means the CSV and this BOLD
    # disagree about which run this is, or the series is truncated. Fitting on
    # whatever was left would emit confounds that look valid and describe
    # almost nothing, and the driver only marks a run failed on a non-zero
    # exit — the same reasoning as the empty-tissue raise below.
    n_keep = n_frames - nss_frames
    if nss_frames < 0 or n_keep < 2:
        raise ValueError(
            f'nss_frames={nss_frames} leaves {n_keep} of {n_frames} frames for '
            'CompCor; need at least 2. Check tools/nss_volumes.csv against this run.'
        )

    # --- aCompCor tissue masks: precompute before loading bold_data so that
    #     bold_data can be freed immediately after ROI extraction. ---
    aseg_img = load_as(aseg, SpatialImage)
    aseg_data = np.round(aseg_img.get_fdata()).astype(int)

    wm_arr = np.isin(aseg_data, [2, 41]).astype(np.uint8)
    csf_arr = np.isin(aseg_data, [4, 14, 15, 43]).astype(np.uint8)
    # Erode WM by 1 voxel to reduce partial-volume contamination at GM boundary
    wm_arr = binary_erosion(wm_arr, iterations=1).astype(np.uint8)

    # Precompute the BOLD voxel → T1w voxel coordinate map for tissue mask warping.
    bold_ref_img = load_as(bold_ref, SpatialImage)
    M_bold_to_t1w_vox = _bold_vox_to_aseg_vox(
        _read_itk_affine(bold2t1w_affine), aseg_img.affine, bold_ref_img.affine
    )
    bold_shape = bold_ref_img.shape[:3]
    gi, gj, gk = np.mgrid[: bold_shape[0], : bold_shape[1], : bold_shape[2]]
    vox_hom = np.ones((4, gi.size))
    vox_hom[0], vox_hom[1], vox_hom[2] = gi.ravel(), gj.ravel(), gk.ravel()
    t1w_coords = (M_bold_to_t1w_vox @ vox_hom)[:3].reshape(3, *bold_shape)
    del gi, gj, gk, vox_hom

    warped_wm = (
        map_coordinates(wm_arr.astype(np.float32), t1w_coords, order=0, mode='constant', cval=0.0)
        > 0.5
    )
    warped_csf = (
        map_coordinates(csf_arr.astype(np.float32), t1w_coords, order=0, mode='constant', cval=0.0)
        > 0.5
    )
    del wm_arr, csf_arr, t1w_coords

    # --- Load BOLD, extract all ROIs, free immediately (~1.28 GB) ---
    # All boolean masks are ready; boolean indexing produces copies, so
    # bold_data can be released as soon as extraction is complete.
    with substage("confounds.load_native_bold"):
        bold_data = bold_img.get_fdata(dtype=np.float32)  # (X, Y, Z, T)
    brain_ts = bold_data[mask_data].T  # (T, n_brain)
    wm_ts = bold_data[warped_wm].T if warped_wm.any() else None
    csf_ts = bold_data[warped_csf].T if warped_csf.any() else None
    del bold_data

    # --- DVARS ---
    diff = np.diff(brain_ts, axis=0)
    dvars = np.concatenate([[np.nan], np.sqrt((diff**2).mean(axis=1))])
    del diff  # nothing below reads it; frees a brain_ts-sized array before tCompCor

    # --- Global signal ---
    # Also the denominator of dvars_mean1000 (its mean over every frame), which
    # _write_confounds takes from this column as written.
    global_signal = brain_ts.mean(axis=1)

    # --- tCompCor: nipype's TCompCor over the brain mask, steady-state frames ---
    #
    # The noise ROI is the top 2% of brain voxels by tSTD after a quadratic
    # detrend, then decomposed like aCompCor. Steady-state frames only, the
    # ranking included: the transient is what makes a voxel high-variance, so a
    # full-series ranking selects the voxels that saturate most (#643).
    steady_brain = brain_ts[nss_frames:].T  # (n_brain, n_keep)
    noise_roi = _tcompcor_voxels(steady_brain)
    t_comp_cor_cols: dict = {}
    if noise_roi.any():
        with substage("confounds.pca"):
            t_comps, t_cumvar = _noise_components(steady_brain[noise_roi], tr)
        t_comps = _pad_nss(t_comps, nss_frames)  # (T, n_tcc)
        print(
            f"  tCompCor: {t_comps.shape[1]} components from {int(noise_roi.sum())} voxels "
            f"({t_cumvar[t_comps.shape[1] - 1]:.1%} variance explained)",
            flush=True,
        )
        for i in range(t_comps.shape[1]):
            t_comp_cor_cols[f't_comp_cor_{i:02d}'] = t_comps[:, i]

    # --- Cosine (DCT) regressors: nipype's high-pass basis at 1/128 Hz ---
    #
    # Built over the steady-state frames and zero on the NSS rows, as fMRIPrep's
    # cosine columns are, so it is the same basis the CompCor fits removed.
    # Count: max(floor(2 * n_keep * TR / 128), 1) - 1, nipype's DCT order less
    # its constant column. Until 2026-10-27 the basis spanned every frame and
    # held floor(2 * n_frames * TR / 128) columns.
    steady_cosines = _cosine_filter(np.zeros((1, n_keep)), tr)[1]  # (n_keep, n_cos)
    cosines = _pad_nss(steady_cosines, nss_frames)
    cosine_cols: dict = {f'cosine_{k + 1:02d}': cosines[:, k] for k in range(cosines.shape[1])}

    # --- aCompCor: WM and CSF components (from pre-extracted ROI arrays) ---
    #
    # An empty tissue mask means the bold→T1w warp is invalid — it does not mean
    # CompCor should be skipped. White matter and the ventricles occupy a large,
    # contiguous share of any whole-brain BOLD, so zero surviving voxels means the
    # BOLD grid was mapped outside the aseg entirely.
    #
    # This previously only warned and continued. The run then exited 0 and wrote a
    # near-empty output that looked valid by filename, so the pod, the driver's
    # own tally, and the Argo workflow all reported success; only downstream
    # output-size verification caught it (one subject's ses-00A, 2026-07-23: ~7 MB
    # vs ~120 MB for its sibling sessions, which is a mostly-zero volume gzipping
    # down). Similarity metrics do not catch it either — that session scored the
    # HIGHEST bold→T1w mutual information of the three, because MI is computed
    # over surviving voxels and inflates as the overlap collapses.
    #
    # extract_subcortical() already raises on the same underlying breakage ("no
    # subcortical voxels survived the aseg warp"); this makes the confounds path
    # consistent with it. The driver marks a run failed on a non-zero exit, so
    # raising here is what records the run as failed and keeps its output from
    # being treated as valid.
    empty_tissues = [
        tissue for tissue, ts in (('wm', wm_ts), ('csf', csf_ts)) if ts is None or ts.shape[1] == 0
    ]
    if empty_tissues:
        raise ValueError(
            f"no {'/'.join(t.upper() for t in empty_tissues)} voxels in BOLD space "
            "after warping the aseg — the bold→T1w registration for this run is invalid"
        )

    comp_cor_cols: dict = {}
    for tissue, ts in [('wm', wm_ts), ('csf', csf_ts)]:
        assert ts is not None  # empty_tissues raised above
        # nipype's ACompCor per mask (merge_method='none'): steady-state frames
        # only (#643), cosine high-pass, per-voxel variance normalisation, SVD,
        # and as many components as explain half the variance. No cap: fMRIPrep
        # sets variance_threshold=0.5 and nothing else.
        with substage("confounds.pca"):
            comps, cumvar = _noise_components(ts[nss_frames:].T, tr)
        n_comp = comps.shape[1]
        comps = _pad_nss(comps, nss_frames)  # (T, n_comp)
        print(
            f"  aCompCor {tissue.upper()}: {n_comp} components "
            f"({cumvar[n_comp - 1]:.1%} variance explained)",
            flush=True,
        )
        for i in range(n_comp):
            comp_cor_cols[f'a_comp_cor_{tissue}_{i:02d}'] = comps[:, i]

    # --- Non-steady-state outlier indicators ---
    nss_outlier_cols = {
        f'non_steady_state_outlier_{i:02d}': (np.arange(n_frames) == i).astype(np.float32)
        for i in range(nss_frames)
    }

    # --- Assemble and write TSV ---
    mp_dict: dict = {}
    for i, col in enumerate(mp_cols):
        mp_dict[col] = mp[:, i]
        mp_dict[f'{col}_derivative1'] = mp_deriv[:, i]
        mp_dict[f'{col}_power2'] = mp_power[:, i]
        mp_dict[f'{col}_derivative1_power2'] = mp_d_pow[:, i]

    confounds = pd.DataFrame(
        {
            't_indx': np.arange(n_frames),
            **nss_outlier_cols,
            **mp_dict,
            'framewise_displacement': fd,
            'dvars': dvars,
            # dvars_mean1000 is inserted here by _write_confounds.
            'global_signal': global_signal,
            **comp_cor_cols,
            **t_comp_cor_cols,
            **cosine_cols,
        }
    )

    out_tsv = outdir / f'{prefix}_desc-confounds_timeseries.tsv'
    n_columns = _write_confounds(confounds, out_tsv)
    print(
        f"  Confounds: {out_tsv.name} ({n_columns} columns × {confounds.shape[0]} frames)",
        flush=True,
    )
    return out_tsv


# ---------------------------------------------------------------------------
# QC summary
# ---------------------------------------------------------------------------
#
# The IQMs and the FuncQC record live in images/shared/func_iqm.py (COPYed to
# /app/func_iqm.py) so that src/equivalence recomputes the record with the very
# same code (openspec change add-fmriprep-equivalence-benchmark, D2).  Imported
# at the top of this file.


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


# SurfaceSampleQC.schema_version as this module writes it; it must equal the
# default in src/metrics/schemas.py (tests/metrics/test_surface_sample_schema_sync.py).
# 1.1 (#859): surf_*_tsnr_median excludes the non-steady-state frames.
SURFACE_QC_SCHEMA_VERSION = "1.1"


def _surface_qc(
    surf_paths: dict[str, Path],
    subcort: "tuple[Path, Path, Path] | None",
    nss_frames: int,
    cortical: "dict | None" = None,
) -> dict:
    """QC for the grayordinate components.

    `cortical` is _cortical_qc's result, measured while the sampled timeseries
    were still in memory. Without it the GIFTIs are read back from
    `surf_paths`, which cost ~5 s a run in 03-04 (2026-10-25).
    """
    if cortical is None:
        cortical = _cortical_qc(
            {
                hemi: np.stack([d.data for d in load_as(path, nib.GiftiImage).darrays], axis=1)
                for hemi, path in surf_paths.items()
            },
            nss_frames,
        )
    qc: dict = dict(cortical)

    if subcort is not None:
        labels = load_as(subcort[1], SpatialImage).get_fdata()
        qc["subcort_n_voxels"] = int((labels > 0).sum())
        qc["subcort_n_structures"] = int(len(np.unique(labels[labels > 0])))
        qc["subcort_space"] = "MNI152NLin2009cAsym"
    return qc


def _cortical_qc(surf_ts: dict[str, np.ndarray], nss_frames: int) -> dict:
    """Per-hemisphere QC of the sampled cortical timeseries, each (n_vert, T).

    Vertex coverage is the fraction of vertices whose timeseries is not
    identically zero — a vertex sampling outside the BOLD field of view reads
    as constant zero, so this is the direct measure of how much cortex the
    acquisition actually covered.

    tSNR is over the steady-state frames only, `nss_frames` onward, for the same
    reason as FuncQC's (func_iqm.func_qc_measures; SurfaceSampleQC 1.1, #859).
    Coverage and NaN fraction still look at every frame: they describe what was
    sampled, not the analysed window.
    """
    qc: dict = {}
    for hemi, ts in surf_ts.items():
        n_vert = ts.shape[0]
        covered = np.any(ts != 0, axis=1)
        steady = ts[:, max(0, nss_frames) :]
        sd = steady.std(axis=1)
        with np.errstate(divide="ignore", invalid="ignore"):
            tsnr = np.where(sd > 0, steady.mean(axis=1) / sd, 0.0)
        qc[f"surf_{hemi}_n_vertices"] = int(n_vert)
        qc[f"surf_{hemi}_coverage_frac"] = round(float(covered.mean()), 4)
        qc[f"surf_{hemi}_nan_frac"] = round(float(np.isnan(ts).mean()), 6)
        qc[f"surf_{hemi}_tsnr_median"] = (
            round(float(np.median(tsnr[covered])), 3) if covered.any() else 0.0
        )
    return qc


def _surface_qc_envelope(
    args: argparse.Namespace,
    timings: dict,
    total_runtime_s: float,
    peak_memory_gb: float,
    container_peak_memory_gb: float = 0.0,
) -> dict:
    """Provenance wrapper for the metrics/surface-sample/ record.

    Every path that produces grayordinates writes that record, not just the
    short one. A run first processed as --emit grayordinate and later
    reprocessed as --emit both would otherwise leave the earlier file in
    place — describing a different run, from a different image, under the
    current run's name.

    schema_version and completed_at are not decoration. The compactor groups
    raw records by schema_version and writes each group to a
    schema_version=<v>/ partition, which is a *projected* partition key on
    surface_sample_compacted — a record without the field lands under
    schema_version=unknown, outside the enum, and Athena then returns zero
    rows with a successful query status rather than an error (#241). Field
    order here is the Glue tables' column order; keep them in step.
    """
    from datetime import datetime, timezone

    return {
        "subject": args.subj,
        "session": args.session,
        "task": args.task,
        "run": args.run,
        "pipeline": args.pipeline,
        "image_tag": args.image_tag,
        "emit": args.emit,
        "stage_timings_s": {k: round(v, 2) for k, v in timings.items()},
        "total_runtime_s": round(total_runtime_s, 2),
        "peak_memory_gb": round(peak_memory_gb, 3),
        "container_peak_memory_gb": round(container_peak_memory_gb, 2),
        "schema_version": SURFACE_QC_SCHEMA_VERSION,
        "completed_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }


def _finish_grayordinate_only(
    args: argparse.Namespace,
    prefix: str,
    surf_paths: dict[str, Path],
    subcort: "tuple[Path, Path, Path] | None",
    timings: dict,
    pipeline_start: float,
    cortical_qc: "dict | None" = None,
) -> None:
    """Tail of the grayordinate-only short path.

    The volumetric QC summary is not produced here: it describes the MNI BOLD
    and confounds, neither of which this path recomputed, and emitting a
    partially-populated copy would overwrite the real one in metrics/.
    """
    total = time.monotonic() - pipeline_start
    peak_gb = _peak_memory_gb()

    qc = {
        **_surface_qc_envelope(args, timings, total, peak_gb, _container_peak_memory_gb()),
        **_surface_qc(surf_paths, subcort, args.nss_frames, cortical_qc),
    }
    qc_path = Path(f"/tmp/{prefix}_surf_qc.json")
    qc_path.write_text(json.dumps(qc))

    print(
        f"\n=== preproc complete (grayordinate only): {prefix} "
        f"({total:.1f}s / {total / 60:.1f}m) ===",
        flush=True,
    )
    print(f"  Peak memory: {peak_gb:.2f} GB", flush=True)
    print(f"  QC summary: {qc_path}", flush=True)


def _peak_memory_gb() -> float:
    """Peak RSS in GB for *this run*.

    Deliberately rusage rather than the cgroup's memory.peak. preproc.py runs
    once per run, but the driver loops a whole session's runs inside one pod,
    and memory.peak is a container-lifetime high-water mark that never resets —
    so run N reports the accumulated maximum over runs 1..N, inflated further by
    page cache from every file written so far. Measured on a six-run session:
    2.51 → 3.12 → 3.80 → 4.44 → 5.07 → 5.59 GB against a 6 G limit, while the
    four task-rest runs were identical in size (383 frames each) and the first
    run matched a single-run pod almost exactly. The climb was the metric, not
    the workload.

    RUSAGE_SELF alone would miss the AFNI and ANTs subprocesses, so this takes
    the max with RUSAGE_CHILDREN — which covers children this process has
    reaped, and resets per invocation as required. The max understates the case
    where parent and child hold their peaks simultaneously; the container figure
    from _container_peak_memory_gb bounds that from above.
    """
    self_kb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    child_kb = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss
    return max(self_kb, child_kb) / 2**20


def _container_peak_memory_gb() -> float:
    """Container-lifetime peak RSS in GB — cgroup v2, then v1, else 0.

    This is the figure the pod's memory limit actually acts on, so it is the one
    to size `limits.memory` against. It covers every process in the container
    and, on a multi-run session, every run so far — which is what makes it wrong
    for the per-run reading and right for the limit.
    """
    for cg in ('/sys/fs/cgroup/memory.peak', '/sys/fs/cgroup/memory/memory.max_usage_in_bytes'):
        try:
            return int(Path(cg).read_text()) / 2**30
        except (FileNotFoundError, ValueError):
            pass
    return 0.0


def parse_args() -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description="BOLD preprocessing: composite warp → scipy MNI warp → mask → confounds"
    )
    p.add_argument("--bold", required=True, type=Path)
    p.add_argument("--brainmask", required=True, type=Path)
    # Required unless --emit confounds, which never leaves native space.
    p.add_argument("--mni-template", type=Path)
    p.add_argument("--bold2t1w-affine", required=True, type=Path)
    p.add_argument("--t1w2mni-affine", type=Path)
    p.add_argument("--t1w2mni-warp", type=Path)
    p.add_argument("--outdir", required=True, type=Path)
    p.add_argument("--subj", required=True)
    p.add_argument("--session", required=True)
    p.add_argument("--run", required=True)
    p.add_argument("--task", required=True)
    p.add_argument("--threads", type=int, default=8)
    p.add_argument(
        "--aseg",
        required=True,
        type=Path,
        help="aseg.mgz from FastSurfer subjects dir (for WM/CSF masks)",
    )
    p.add_argument(
        "--motion-file", required=True, type=Path, help="ABCD 3dvolreg motion parameter TSV"
    )
    p.add_argument(
        "--nss-frames",
        required=True,
        type=int,
        help=(
            "Non-steady-state frames at the start of the session's runs (config/nss_volumes.csv). "
            "On GE a run of a known length takes its length's count instead (images/shared/nss.py)"
        ),
    )
    p.add_argument(
        "--pipeline",
        default="cloudpipe_minproc",
        help="Pipeline name written into QC JSON provenance",
    )
    p.add_argument(
        "--image-tag", default="", help="Docker image tag written into QC JSON provenance"
    )
    p.add_argument(
        "--emit",
        default="volumetric",
        choices=["volumetric", "grayordinate", "both", "confounds"],
        help="Which derivatives to produce. 'grayordinate' skips the "
        "composite warp and 4D MNI warp and reuses an existing "
        "MNI BOLD supplied via --mni-bold-in. 'confounds' writes only "
        "the confounds TSV.",
    )
    p.add_argument(
        "--surf-dir",
        type=Path,
        help="FastSurfer surf/ directory (?h.white, ?h.pial). Required unless --emit volumetric.",
    )
    p.add_argument(
        "--mni-bold-in",
        type=Path,
        help="Existing MNI BOLD for --emit grayordinate. The short "
        "path does not recompute it; the driver recovers it "
        "from the run's existing volumetric derivative.",
    )
    p.add_argument(
        "--ribbon-depths",
        type=int,
        default=5,
        help="Sample points across the cortical ribbon per vertex",
    )
    args = p.parse_args()

    if args.emit in ("grayordinate", "both") and args.surf_dir is None:
        p.error("--surf-dir is required unless --emit volumetric")
    if args.emit == "grayordinate" and args.mni_bold_in is None:
        p.error("--mni-bold-in is required for --emit grayordinate")
    if args.emit != "confounds":
        for flag in ("mni_template", "t1w2mni_affine", "t1w2mni_warp"):
            if getattr(args, flag) is None:
                p.error(f"--{flag.replace('_', '-')} is required unless --emit confounds")
    return args


# Exit code for "a required input does not exist". Distinct from 1 (a real
# compute failure) so a run the upstream QC gate already rejected is
# distinguishable at a glance in the log, in the driver, and in Athena. Issue
# #222: `bold-to-t1w` exits 65 on its relative-NMI floor and its driver
# discards the run's output directory, so this run's transform is *supposed* to
# be absent — but antsApplyTransforms discovered that at Stage 2 and the run
# died with a 25-line CalledProcessError traceback indistinguishable from an
# OOM or an ANTs crash.
#
# Deliberately absent from the func-preproc retryStrategy expression (which
# retries "64", "75", "143" only): a missing upstream artifact is not
# transient, and a retry would re-download the same empty prefix eight times
# while spending the session's shared retry budget.
EXIT_MISSING_INPUT = 66


def missing_inputs(args: argparse.Namespace) -> list[str]:
    """Required input paths that do not exist, as `flag: path` strings.

    Which inputs are actually read depends on --emit, and over-checking would
    turn a working configuration into a refusal: the grayordinate short path
    skips Stages 2-5 and Stage 6, so it never opens the brain mask or the
    motion file, and only that path passes --mni-bold-in. The T1w→MNI pair is
    required on every path but --emit confounds — the short path still warps
    the subcortical block with it (extract_subcortical). --emit confounds reads
    Stage 6's inputs only.
    """
    required = [
        ("--bold", args.bold),
        ("--aseg", args.aseg),
        ("--bold2t1w-affine", args.bold2t1w_affine),
    ]
    if args.emit != "confounds":
        required += [
            ("--mni-template", args.mni_template),
            ("--t1w2mni-affine", args.t1w2mni_affine),
            ("--t1w2mni-warp", args.t1w2mni_warp),
        ]
    if args.emit in ("volumetric", "both", "confounds"):
        required += [("--brainmask", args.brainmask), ("--motion-file", args.motion_file)]
    if args.emit in ("grayordinate", "both"):
        required.append(("--surf-dir", args.surf_dir))
    if args.emit == "grayordinate":
        required.append(("--mni-bold-in", args.mni_bold_in))
    return [f"{flag}: {path}" for flag, path in required if not Path(path).exists()]


def decompress_native_bold(bold: Path, outdir: Path, threads: int) -> Path:
    """The native BOLD as an uncompressed .nii, decompressed once for the run.

    Four readers open it: Stage 1 (its first frames), Stage 3's warp, the
    cortical ribbon sampling and the confounds. nibabel cannot seek in a gzip
    stream, so each full read decompressed all ~620 MB again: 4.6 + 4.6 + 5.1 s
    a run in SUBSTAGES (2026-10-24). An uncompressed .nii is read straight
    from disk instead.

    The copy goes in a hidden directory under `outdir` so that none of the
    driver's publish globs can match it, and is removed at exit. An input that
    is not gzipped, or a host without pigz, is used as it is.
    """
    if not str(bold).endswith(".nii.gz") or not shutil.which("pigz"):
        return bold
    scratch = Path(tempfile.mkdtemp(prefix=".native-", dir=outdir))
    atexit.register(shutil.rmtree, scratch, True)
    local = scratch / Path(bold).name[: -len(".gz")]
    with substage("native.decompress"), open(local, "wb") as fh:
        subprocess.run(["pigz", "-d", "-c", "-p", str(threads), str(bold)], stdout=fh, check=True)
    return local


def refuse_if_inputs_missing(args: argparse.Namespace, prefix: str) -> None:
    """Exit EXIT_MISSING_INPUT if any required input is absent, computing nothing.

    Runs before Stage 1 rather than letting the first program that opens the
    file decide: the failure this replaces was antsApplyTransforms exiting 1 at
    Stage 2, which surfaced as a CalledProcessError traceback that reads exactly
    like a crash. See EXIT_MISSING_INPUT.
    """
    absent = missing_inputs(args)
    if not absent:
        return
    for item in absent:
        print(f"[preproc] MISSING INPUT {item}", flush=True)
    hint = ""
    if any(item.startswith("--bold2t1w-affine") for item in absent):
        hint = " (bold-to-t1w rejected this run on its QC floor and discarded the transform)"
    print(
        f"[preproc] SKIPPING {prefix} — required input(s) absent{hint}; "
        f"nothing computed, exiting {EXIT_MISSING_INPUT}",
        flush=True,
    )
    sys.exit(EXIT_MISSING_INPUT)


def _purge_partial_surface(outdir: Path, prefix: str) -> None:
    """Remove the surface outputs a failed Stage 5b left behind.

    If write_ribbon_gifti succeeded and extract_subcortical then failed, the
    cortical GIFTIs are still on disk; left there, the driver's component glob
    would find them and tar an INCOMPLETE components set that passes as a
    success and breaks Stage 2. These globs mirror the driver's.
    """
    for pat in (
        f"{prefix}_hemi-*_space-fsnative_bold.func.gii",
        f"{prefix}_*desc-subcort*",
        f"{prefix}_desc-subcort_labellist.txt",
    ):
        for stale in outdir.glob(pat):
            stale.unlink(missing_ok=True)


def _estimate_confounds(
    args: argparse.Namespace, prefix: str, bold_ref: Path, timings: dict
) -> Path:
    """Stage 6, the one call both the full path and --emit confounds make."""
    print("\n--- Stage 6: Confound Estimation ---", flush=True)
    with timed_stage("confounds", timings):
        return compute_confounds(
            bold=args.bold,
            brainmask=args.brainmask,
            aseg=args.aseg,
            bold2t1w_affine=args.bold2t1w_affine,
            motion_file=args.motion_file,
            outdir=args.outdir,
            prefix=prefix,
            bold_ref=bold_ref,
            nss_frames=args.nss_frames,
        )


def run_nss_frames(bold: Path, session_nss: int, task: str) -> int:
    """The run's NSS count from its session's: on GE a known run length decides.

    `--nss-frames` is the session's count from config/nss_volumes.csv. Ten GE sessions
    scanned rest and n-back with software that drops different numbers of frames, so
    the run's own length is read here (images/shared/nss.py).
    """
    shape = load_as(bold, SpatialImage).shape
    n_frames = shape[3] if len(shape) > 3 else 1
    print(f"[nss] {nss_describe(session_nss, task, n_frames)}", flush=True)
    return nss_for_run(session_nss, task, n_frames)


def main() -> None:
    args = parse_args()
    args.outdir.mkdir(parents=True, exist_ok=True)
    os.environ["ITK_GLOBAL_DEFAULT_NUMBER_OF_THREADS"] = str(args.threads)

    prefix = f"{args.subj}_{args.session}_{args.task}_{args.run}"

    print(f"=== preproc: {prefix} ===", flush=True)

    refuse_if_inputs_missing(args, prefix)

    # At exit, however the run ends (including sys.exit on a failure), so a
    # failed run still says where its time went.
    atexit.register(print_substages)
    pipeline_start = time.monotonic()
    _timings: dict = {}

    args.bold = decompress_native_bold(args.bold, args.outdir, args.threads)

    # The session's count becomes the run's here, before any stage reads it, so the
    # reference, the confounds and the FuncQC record all use the same value.
    args.nss_frames = run_nss_frames(args.bold, args.nss_frames, args.task)

    print(
        f"\n--- Stage 1: Extract BOLD reference (mean of frames {args.nss_frames} onward) ---",
        flush=True,
    )
    with timed_stage("boldref", _timings):
        bold_ref = extract_bold_ref(args.bold, args.outdir, prefix, args.nss_frames)

    # The confounds-only re-run: Stage 6 straight after Stage 1, through the
    # same call the full path makes, so the TSV is the one a full run of this
    # image would write. No QC record: the published one describes the MNI BOLD
    # this path keeps, and confounds_rerun.py patches its confound counts.
    if args.emit == "confounds":
        print("\n--- Stages 2-5b: SKIPPED (--emit confounds) ---", flush=True)
        _estimate_confounds(args, prefix, bold_ref, _timings)
        total = time.monotonic() - pipeline_start
        print(
            f"\n=== preproc complete (confounds only): {prefix} "
            f"({total:.1f}s / {total / 60:.1f}m) ===",
            flush=True,
        )
        print(f"  Peak memory: {_peak_memory_gb():.2f} GB", flush=True)
        return

    # Stages 2-5 produce the volumetric derivative. On a grayordinate-only
    # rerun they are skipped entirely — that warp chain is the expensive part —
    # and the MNI BOLD is taken from the run's existing derivative instead.
    if args.emit == "grayordinate":
        print("\n--- Stages 2-5: SKIPPED (--emit grayordinate) ---", flush=True)
        print(f"  reusing MNI BOLD: {args.mni_bold_in}", flush=True)
        mni_bold = args.mni_bold_in
        mask_mni = None
        masked_ts = None
    else:
        print("\n--- Stage 2: Precompute composite warp (bold→T1w→MNI) ---", flush=True)
        with timed_stage("composite_warp", _timings):
            composite_warp = precompute_composite_warp(
                bold_ref=bold_ref,
                mni_template=args.mni_template,
                bold2t1w_affine=args.bold2t1w_affine,
                t1w2mni_affine=args.t1w2mni_affine,
                t1w2mni_warp=args.t1w2mni_warp,
                outdir=args.outdir,
            )

        print("\n--- Stage 3: Warp unmasked BOLD → MNI (cubic B-spline) ---", flush=True)
        with timed_stage("4d_warp", _timings):
            warped = warp_bold(
                bold=args.bold,
                mni_template=args.mni_template,
                composite_warp=composite_warp,
                outdir=args.outdir,
                prefix=prefix,
                threads=args.threads,
            )

        print("\n--- Stage 4: Warp brain mask → MNI (NearestNeighbor) ---", flush=True)
        with timed_stage("mask_warp", _timings):
            mask_mni = warp_mask_to_mni(
                brainmask=args.brainmask,
                mni_template=args.mni_template,
                composite_warp=composite_warp,
                outdir=args.outdir,
                prefix=prefix,
                coords=warped.coords,
            )
        warped.coords = None

        composite_warp.unlink()  # ~200 MB; not needed after Stage 4

        print("\n--- Stage 5: Write the masked MNI BOLD, then read it back ---", flush=True)
        # The read-back runs inside the "masking" timing rather than under a
        # key of its own: a new timed_stage key must also be declared in both
        # Glue stage_timings_s structs (terraform/modules/metrics/main.tf), or
        # Athena silently drops it — see tests/metrics/test_stage_timings_struct.py.
        # It runs before Stage 5b, so a corrupt file costs no surface work. Not
        # on the grayordinate short path: that reuses an MNI BOLD it did not
        # warp, so there is no in-memory mean to check against. Since
        # 2026-10-24 "masking" also holds the write and its one compression,
        # which "4d_warp" used to (stage_timings_s, docs/metrics_data_dictionary.md).
        with timed_stage("masking", _timings):
            mni_bold = write_mni_bold(
                warped,
                args.outdir / f"{prefix}_space-MNI152NLin2009cAsym_bold.nii.gz",
                args.threads,
                mask=np.asanyarray(load_as(mask_mni, SpatialImage).dataobj) > 0,
            )
            with substage("masking.readback"):
                masked_ts = verify_mni_bold_readback(mni_bold, mask_mni, warped.mean_map)
        del warped

    surf_paths: dict[str, Path] = {}
    subcort: tuple[Path, Path, Path] | None = None
    cortical_qc: dict | None = None
    if args.emit in ("grayordinate", "both"):
        print("\n--- Stage 5b: Grayordinate extraction ---", flush=True)
        try:
            with timed_stage("grayordinates", _timings):
                surf_ts = sample_cortical_ribbon(
                    bold=args.bold,
                    bold_ref=bold_ref,
                    aseg=args.aseg,
                    surf_dir=args.surf_dir,
                    bold2t1w_affine=args.bold2t1w_affine,
                    n_depths=args.ribbon_depths,
                    threads=args.threads,
                )
                surf_paths = write_ribbon_gifti(surf_ts, args.outdir, prefix)
                subcort = extract_subcortical(
                    mni_bold=mni_bold,
                    aseg=args.aseg,
                    mni_template=args.mni_template,
                    t1w2mni_affine=args.t1w2mni_affine,
                    t1w2mni_warp=args.t1w2mni_warp,
                    outdir=args.outdir,
                    prefix=prefix,
                    masked_ts=masked_ts,
                    mask_mni=mask_mni,
                )
            # Measured now, while the timeseries are in memory, rather than
            # read back from the GIFTIs in the QC block. Guarded on its own:
            # QC never costs a derivative, so a failure here only leaves
            # cortical_qc None and the QC block falls back to the files.
            try:
                with substage("qc_summary.surface_qc"):
                    cortical_qc = _cortical_qc(surf_ts, args.nss_frames)
            except Exception:
                traceback.print_exc()
            surf_ts = None  # type: ignore[assignment]
        except Exception:
            # On --emit both the volumetric MNI BOLD is already computed (Stage
            # 5) and is a complete derivative on its own. A surface-sampling
            # failure must not discard it — downgrade this run to volumetric
            # only: leave surf_paths empty so the driver writes no components
            # tarball, let Stages 6+ and the volumetric tarball proceed, and let
            # the absent Stage 1 marker be what records the surface-sample
            # failure. The driver keeps func-preproc and surface-sample as
            # independent per-run outcomes, so this reads as "volumetric
            # succeeded, surface failed" rather than a whole-run failure.
            #
            # On --emit grayordinate there is nothing to downgrade to: the
            # volumetric already exists in S3 and Stages 2-5 were skipped, so the
            # run's only product is the surface. Re-raise and fail it.
            if args.emit == "grayordinate":
                raise
            print(
                "[preproc] WARNING: Stage 5b (grayordinate extraction) failed; "
                f"downgrading {prefix} to volumetric-only",
                flush=True,
            )
            traceback.print_exc()
            surf_ts = None
            surf_paths = {}
            subcort = None
            _purge_partial_surface(Path(args.outdir), prefix)

    # Confounds belong to the volumetric derivative. A grayordinate-only rerun
    # already has them in the existing tarball, and recomputing would burn the
    # aCompCor PCA for a file nobody consumes.
    if args.emit == "grayordinate":
        _finish_grayordinate_only(
            args,
            prefix,
            surf_paths,
            subcort,
            _timings,
            pipeline_start,
            cortical_qc,
        )
        return

    confounds_tsv = _estimate_confounds(args, prefix, bold_ref, _timings)

    total = time.monotonic() - pipeline_start
    print(f"\n=== preproc complete: {prefix} ({total:.1f}s / {total / 60:.1f}m) ===", flush=True)
    print(f"  MNI BOLD : {mni_bold}", flush=True)

    peak_gb = _peak_memory_gb()
    container_gb = _container_peak_memory_gb()
    print(
        f"  Peak memory: {peak_gb:.2f} GB this run, {container_gb:.2f} GB container to date",
        flush=True,
    )

    # QC is descriptive and runs after every derivative is already on disk, so
    # nothing in here is worth a run: the driver reads a non-zero exit as "every
    # derivative this run was asked for is lost" and deletes the work dir. A
    # missing metrics record costs one row in Athena; an exception here would
    # cost the MNI BOLD, the confounds and the surfaces (#119).
    try:
        confounds_df = pd.read_csv(confounds_tsv, sep='\t', na_values='n/a')
        # func_qc covers the IQMs; nib.load here is header-only, so it is inside.
        # The IQMs measure the read-back's in-mask matrix, the published file as
        # read once, rather than decompressing it a second time.
        with substage("qc_summary.func_qc"):
            # Stage 4 ran: only grayordinate-only skips it, and that returned above.
            assert mask_mni is not None
            qc = compute_func_qc_summary(
                confounds=confounds_df,
                bold_img=load_as(args.bold, SpatialImage),
                mni_bold=mni_bold,
                mask_mni=mask_mni,
                stage_timings=_timings,
                total_runtime_s=total,
                peak_memory_gb=peak_gb,
                args=args,
                container_peak_memory_gb=container_gb,
                masked_ts=masked_ts,
            )
        masked_ts = None
        # The volumetric record goes out FIRST, before any surface work. The
        # note above reasons that a missing metrics record costs one row in
        # Athena — but with the surface block ordered first, a failure in
        # _surface_qc or its write lost the volumetric row too, on a run whose
        # volumetric derivative and QC had both completed. Writing it here costs
        # one extra write on the --emit both path and bounds the loss to the
        # surface row.
        qc_path = Path(f"/tmp/{prefix}_qc.json")
        qc_path.write_text(json.dumps(qc))
        print(f"  QC summary: {qc_path}", flush=True)

        if surf_paths:
            # Computed once and used twice: folded into the volumetric QC for a
            # single per-run view, and written to metrics/surface-sample/ so that
            # prefix never carries a stale record from an earlier short-path run.
            try:
                with substage("qc_summary.surface_qc"):
                    surf_metrics = _surface_qc(surf_paths, subcort, args.nss_frames, cortical_qc)
                qc.update(surf_metrics)
                qc_path.write_text(json.dumps(qc))  # re-write with surf folded in
                Path(f"/tmp/{prefix}_surf_qc.json").write_text(
                    json.dumps(
                        {
                            **_surface_qc_envelope(args, _timings, total, peak_gb, container_gb),
                            **surf_metrics,
                        }
                    )
                )
            except Exception:
                traceback.print_exc()
                print(
                    f"[preproc] WARNING: surface QC failed for {prefix}; the "
                    "volumetric metrics record above still stands. Derivatives "
                    "are unaffected.",
                    flush=True,
                )
    except Exception:
        traceback.print_exc()
        print(
            f"[preproc] WARNING: QC summary failed for {prefix}; no metrics record "
            "will be written for this run. Derivatives are unaffected.",
            flush=True,
        )


if __name__ == "__main__":
    main()
