"""Columns each compacted Glue table declares `double`. GENERATED: do not edit.

Written by scripts/gen_glue_double_columns.py from the `*_compacted` tables in
terraform/modules/metrics/main.tf. compactor.cast_to_declared() casts an
integer-typed column in this set to float64, since Athena cannot read INT64
Parquet as `double`."""

DOUBLE_COLUMNS: dict[str, frozenset[str]] = {
    "anat_qc": frozenset(
        {
            "efc",
            "fber",
            "cnr",
            "cjv",
            "wm2max",
            "fwhm_x_mm",
            "fwhm_y_mm",
            "fwhm_z_mm",
            "fwhm_avg_mm",
            "etiv_mm3",
            "total_brain_vol_mm3",
            "lh_cortex_vol_mm3",
            "rh_cortex_vol_mm3",
            "wm_vol_mm3",
            "subcort_gm_vol_mm3",
            "lh_mean_thickness_mm",
            "rh_mean_thickness_mm",
            "lh_surface_area_mm2",
            "rh_surface_area_mm2",
        }
    ),
    "costs": frozenset(
        {
            "total_cost_usd",
            "cpu_cost_usd",
            "memory_cost_usd",
            "gpu_cost_usd",
            "total_adjustment_usd",
            "scraped_total_cost_usd",
            "idle_cost_usd",
        }
    ),
    "fsqc_qc": frozenset(
        {
            "wm_snr_orig",
            "gm_snr_orig",
            "wm_snr_norm",
            "gm_snr_norm",
            "cc_size",
            "holes_lh",
            "holes_rh",
            "defects_lh",
            "defects_rh",
            "topo_lh",
            "topo_rh",
            "con_snr_lh",
            "con_snr_rh",
            "rot_tal_x",
            "rot_tal_y",
            "rot_tal_z",
            "n_outlier_norms",
            "n_outlier_sample_nonpar",
            "n_outlier_sample_param",
            "hypothalamus_whole_left_mm3",
            "hypothalamus_whole_right_mm3",
        }
    ),
    "func_preproc": frozenset(
        {
            "tr_seconds",
            "mean_fd",
            "median_fd",
            "max_fd",
            "pct_fd_above_0p5",
            "mean_dvars",
            "dvars_std",
            "mean_global_signal",
            "tsnr_median",
            "gcor",
            "aor",
            "aqi",
            "total_runtime_s",
            "peak_memory_gb",
            "container_peak_memory_gb",
            "surf_l_coverage_frac",
            "surf_l_nan_frac",
            "surf_l_tsnr_median",
            "surf_r_coverage_frac",
            "surf_r_nan_frac",
            "surf_r_tsnr_median",
        }
    ),
    "pod_costs": frozenset(
        {
            "total_cost_usd",
            "cpu_cost_usd",
            "memory_cost_usd",
            "gpu_cost_usd",
            "pv_cost_usd",
            "network_cost_usd",
            "total_adjustment_usd",
            "runtime_minutes",
            "cpu_core_hours",
            "ram_gb_hours",
            "gpu_hours",
            "cpu_efficiency",
            "ram_efficiency",
            "node_effective_usd_per_hour",
            "node_ondemand_usd_per_hour",
            "idle_cost_usd",
            "main_cpu_core_seconds",
            "main_cpu_efficiency",
            "main_mem_mean_gb",
            "main_mem_peak_gb",
            "main_mem_peak_ratio",
        }
    ),
    "registration": frozenset(
        {
            "jac_det_min",
            "jac_det_max",
            "jac_det_mean",
            "jac_det_std",
            "jac_det_frac_negative",
            "log_jac_std",
            "log_jac_p01",
            "log_jac_p99",
            "log_jac_min",
            "log_jac_max",
            "log_jac_frac_beyond_1p5",
            "log_jac_frac_beyond_3",
            "ice_p95_mm",
            "ice_p99_mm",
            "ice_max_mm",
            "none_lncc",
            "none_jac_det_frac_negative",
            "affine_tal_dev_mm",
            "none_affine_tal_dev_mm",
        }
    ),
    "step_outcomes": frozenset(),
    "subject_manifests": frozenset(),
    "surface_sample": frozenset(
        {
            "total_runtime_s",
            "peak_memory_gb",
            "container_peak_memory_gb",
            "surf_l_coverage_frac",
            "surf_l_nan_frac",
            "surf_l_tsnr_median",
            "surf_r_coverage_frac",
            "surf_r_nan_frac",
            "surf_r_tsnr_median",
        }
    ),
    "tissue_masks": frozenset(
        {
            "dseg_gm_vol_mm3",
            "dseg_wm_vol_mm3",
            "dseg_csf_vol_mm3",
            "probseg_gm_vol_mm3",
            "probseg_wm_vol_mm3",
            "probseg_csf_vol_mm3",
            "agreement_gm",
            "agreement_wm",
            "agreement_csf",
        }
    ),
    "workflow_runs": frozenset(
        {
            "pending_duration_s",
        }
    ),
}
