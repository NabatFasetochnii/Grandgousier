from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from grandgousier.astrometry.gaia_wcs_com import (
    GAIA_WCS_COM_ALGORITHM,
    GAIA_WCS_COM_POLICY,
)
from grandgousier.catalogs.gaia_query import GAIA_AUTOMATIC_CATALOG_DEFAULT_MAG_LIMIT
from grandgousier.photometry.error_model import PHYSICAL_APERTURE_ERROR_MODEL


STAGE2_RECIPE_STAGE3_SCALE_V1 = "stage3_scale_v1"
STAGE2_RECIPE_PHOTOMETRY_CATALOG_V1 = "photometry_catalog_v1"
CURRENT_PIPELINE_RECIPE_VERSION = "field_pipeline_v10"
SUPPORTED_STAGE2_RECIPES = (
    STAGE2_RECIPE_STAGE3_SCALE_V1,
    STAGE2_RECIPE_PHOTOMETRY_CATALOG_V1,
)

READY_STAGE3_RECIPE = "READY_STAGE3_RECIPE"
READY_STAGE2_RECIPE = "READY_STAGE2_RECIPE"
RECIPE_MISMATCH = "RECIPE_MISMATCH"
MISSING_PROVENANCE = "MISSING_PROVENANCE"


_STAGE3_SCALE_V1_PROCESS_KWARGS: dict[str, Any] = {
    "photometry_estimator": "adaptive_ellipse",
    "astrometric_centering_algorithm": GAIA_WCS_COM_ALGORITHM,
    "local_com_max_shift_pix": GAIA_WCS_COM_POLICY["local_com_max_shift_pix"],
    "frame_shift_min_matches": GAIA_WCS_COM_POLICY["frame_shift_min_matches"],
    "frame_shift_max_robust_scatter_pix": GAIA_WCS_COM_POLICY[
        "frame_shift_max_robust_scatter_pix"
    ],
    "frame_shift_max_absolute_pix": GAIA_WCS_COM_POLICY[
        "frame_shift_max_absolute_pix"
    ],
    "crowded_arcsec": GAIA_WCS_COM_POLICY["crowded_arcsec"],
    "blended_arcsec": GAIA_WCS_COM_POLICY["blended_arcsec"],
    "dynamic_separation": GAIA_WCS_COM_POLICY["dynamic_separation"],
    "dynamic_seeing_factor": GAIA_WCS_COM_POLICY["dynamic_seeing_factor"],
    "dynamic_aperture_factor": GAIA_WCS_COM_POLICY["dynamic_aperture_factor"],
    "dynamic_crowding_factor": GAIA_WCS_COM_POLICY["dynamic_crowding_factor"],
    "fwhm_header_unit": GAIA_WCS_COM_POLICY["fwhm_header_unit"],
    "aperture_correction_plane_policy": "evidence",
    "working_catalog_mag_limit": 19.0,
    "max_working_sources_per_frame": 2000,
    "catalog_edge_margin_pix": 20.0,
    "exclude_bad_pre_qc_frames": True,
    "enable_detection_branch": True,
    "enable_psf_field_diagnostics": True,
    "aperture_correction_context_diagnostics": True,
    "pre_qc_detailed_percentiles": True,
    "ensemble_min_ref_stars_per_frame": 20,
    "exclude_candidates_from_ensemble": True,
    "candidate_ensemble_until_converged": True,
    "candidate_ensemble_convergence_max_iterations": 10,
    "candidate_ensemble_growth_policy": "initial_only",
    "enable_photometric_frame_qc": True,
    "enable_color_calibration": True,
    "target_max_sep_arcsec": -1.0,
    "export_target_light_curve": False,
    "enable_spatial_ensemble": False,
}

_PHOTOMETRY_CATALOG_V1_PROCESS_KWARGS: dict[str, Any] = {
    **_STAGE3_SCALE_V1_PROCESS_KWARGS,
    "random_error_model": PHYSICAL_APERTURE_ERROR_MODEL,
    "enable_detection_branch": True,
    "require_detection_support": False,
    "enable_psf_field_diagnostics": False,
    "aperture_correction_context_diagnostics": False,
    "pre_qc_detailed_percentiles": False,
    "enable_photometric_frame_qc": False,
    "enable_color_calibration": False,
    "target_max_sep_arcsec": -1.0,
    "export_target_light_curve": False,
    "export_candidate_light_curves": False,
    "export_candidate_plots": False,
    "exclude_candidates_from_ensemble": False,
    "candidate_ensemble_max_iterations": 1,
    "candidate_ensemble_until_converged": False,
    "enable_intrinsic_variability_candidates": False,
    "enable_low_amplitude_intrinsic_candidates": False,
    "skip_field_report": True,
    "skip_object_qc": True,
    "skip_target_resolution": True,
    "enable_aperture_stability_qc": False,
    "skip_random_error_validation": True,
    "make_light_curve_summary": False,
}


@dataclass(frozen=True)
class Stage2RecipeCompatibility:
    required_recipe: str
    status: str
    mismatch_reasons: tuple[str, ...] = ()
    compatibility_notes: tuple[str, ...] = ()
    provenance_source: str = "pipeline_runs.recipe_json"

    @property
    def ready(self) -> bool:
        return self.status == READY_STAGE3_RECIPE

    @property
    def stage2_ready(self) -> bool:
        return self.status in {READY_STAGE3_RECIPE, READY_STAGE2_RECIPE}

    def to_dict(self) -> dict[str, Any]:
        return {
            "required_recipe": self.required_recipe,
            "status": self.status,
            "mismatch_reasons": list(self.mismatch_reasons),
            "compatibility_notes": list(self.compatibility_notes),
            "provenance_source": self.provenance_source,
        }


def stage2_recipe_process_kwargs(recipe: str) -> dict[str, Any]:
    if recipe == STAGE2_RECIPE_STAGE3_SCALE_V1:
        values = dict(_STAGE3_SCALE_V1_PROCESS_KWARGS)
    elif recipe == STAGE2_RECIPE_PHOTOMETRY_CATALOG_V1:
        values = dict(_PHOTOMETRY_CATALOG_V1_PROCESS_KWARGS)
    else:
        raise ValueError(f"Unsupported Stage-2 recipe: {recipe}")
    values["stage2_recipe"] = recipe
    return values


def validate_astrometric_centering_algorithm(algorithm: str) -> None:
    if algorithm != GAIA_WCS_COM_ALGORITHM:
        raise ValueError(f"astrometric_centering_algorithm must be {GAIA_WCS_COM_ALGORITHM!r}")


def assess_stage2_recipe_json(
    recipe_json: Mapping[str, Any] | None,
    *,
    required_recipe: str = STAGE2_RECIPE_STAGE3_SCALE_V1,
) -> Stage2RecipeCompatibility:
    """Classify persisted Stage-2 provenance for Stage-3 use.

    The contract deliberately compares only scientific settings that determine
    whether a published SCIENCE product is compatible with the validated
    Stage-3 scale workflow. It does not compare paths, run ids, output options,
    calibration names, frame lists, or quality-gate outcomes.

    ``stage3_scale_v1`` emits ``ensemble_min_ref_stars_per_frame=20``.
    The GPX_TF17_2 production acceptance includes a real 29-frame V series with
    22 usable references, so 20 is the validated archive-wide threshold. Runs
    already produced with the previous canonical value 30 remain compatible;
    compatibility therefore accepts exactly the validated values {20, 30} and
    reports 30 as a compatibility note rather than silently normalizing it.
    """

    if required_recipe not in SUPPORTED_STAGE2_RECIPES:
        raise ValueError(f"Unsupported Stage-2 recipe: {required_recipe}")
    if not isinstance(recipe_json, Mapping) or not recipe_json:
        return Stage2RecipeCompatibility(
            required_recipe=required_recipe,
            status=MISSING_PROVENANCE,
            mismatch_reasons=("missing:pipeline_runs.recipe_json",),
        )

    if required_recipe == STAGE2_RECIPE_PHOTOMETRY_CATALOG_V1:
        return _assess_photometry_catalog_recipe_json(recipe_json)

    quality_policy = recipe_json.get("quality_policy")
    if not isinstance(quality_policy, Mapping):
        quality_policy = {}

    required_values: tuple[tuple[str, Any, Any], ...] = (
        ("photometry_estimator", recipe_json.get("photometry_estimator"), "adaptive_ellipse"),
        (
            "aperture_correction_plane_policy",
            recipe_json.get("aperture_correction_plane_policy"),
            "evidence",
        ),
        ("working_catalog_mag_limit", recipe_json.get("working_catalog_mag_limit"), 19.0),
        (
            "max_working_sources_per_frame",
            recipe_json.get("max_working_sources_per_frame"),
            2000,
        ),
        ("catalog_edge_margin_pix", recipe_json.get("catalog_edge_margin_pix"), 20.0),
        (
            "exclude_bad_pre_qc_frames",
            recipe_json.get("exclude_bad_pre_qc_frames"),
            True,
        ),
        (
            "quality_policy.detection_branch_enabled",
            quality_policy.get("detection_branch_enabled"),
            True,
        ),
        (
            "enable_psf_field_diagnostics",
            recipe_json.get("enable_psf_field_diagnostics"),
            True,
        ),
        (
            "exclude_candidates_from_ensemble",
            recipe_json.get("exclude_candidates_from_ensemble"),
            True,
        ),
        (
            "candidate_ensemble_until_converged",
            recipe_json.get("candidate_ensemble_until_converged"),
            True,
        ),
        (
            "candidate_ensemble_convergence_max_iterations",
            recipe_json.get("candidate_ensemble_convergence_max_iterations"),
            10,
        ),
        (
            "candidate_ensemble_growth_policy",
            recipe_json.get("candidate_ensemble_growth_policy"),
            "initial_only",
        ),
        (
            "enable_photometric_frame_qc",
            recipe_json.get("enable_photometric_frame_qc"),
            True,
        ),
        (
            "color_calibration_requested",
            recipe_json.get("color_calibration_requested"),
            True,
        ),
        ("enable_spatial_ensemble", recipe_json.get("enable_spatial_ensemble"), False),
    )

    missing: list[str] = []
    mismatch: list[str] = []
    notes: list[str] = []

    # A working-catalog run has the automatic recipe, even if the canonical
    # catalog it promoted to has the same name as an explicitly selected catalog.
    catalog_provenance = recipe_json.get("working_catalog_provenance")
    if recipe_json.get("automatic_gaia_catalog") is True or isinstance(
        catalog_provenance, Mapping
    ):
        if not isinstance(catalog_provenance, Mapping) or "magnitude_limit" not in catalog_provenance:
            missing.append("missing:working_catalog_provenance.magnitude_limit")
        elif not _semantic_equal(
            catalog_provenance["magnitude_limit"],
            GAIA_AUTOMATIC_CATALOG_DEFAULT_MAG_LIMIT,
        ):
            mismatch.append(
                "working_catalog_provenance.magnitude_limit:expected="
                f"{_fmt(GAIA_AUTOMATIC_CATALOG_DEFAULT_MAG_LIMIT)},"
                f"actual={_fmt(catalog_provenance['magnitude_limit'])}"
            )
        required_values += (
            (
                "quality_policy.require_detection_support_effective",
                quality_policy.get("require_detection_support_effective"),
                False,
            ),
        )

    for name, actual, expected in required_values:
        if actual is None:
            missing.append(f"missing:{name}")
            continue
        if not _semantic_equal(actual, expected):
            mismatch.append(f"{name}:expected={_fmt(expected)},actual={_fmt(actual)}")

    ensemble_value = recipe_json.get("ensemble_min_ref_stars_per_frame")
    if ensemble_value is None:
        missing.append("missing:ensemble_min_ref_stars_per_frame")
    else:
        try:
            ensemble_min = int(ensemble_value)
        except (TypeError, ValueError):
            mismatch.append(
                "ensemble_min_ref_stars_per_frame:expected_one_of=20|30,"
                f"actual={_fmt(ensemble_value)}"
            )
        else:
            if ensemble_min not in {20, 30}:
                mismatch.append(
                    "ensemble_min_ref_stars_per_frame:expected_one_of=20|30,"
                    f"actual={ensemble_min}"
                )
            elif ensemble_min != 20:
                notes.append(
                    "ensemble_min_ref_stars_per_frame:"
                    f"canonical=20,compatible_previous={ensemble_min}"
                )

    recipe_version = recipe_json.get("recipe_version")
    if recipe_version is None:
        missing.append("missing:recipe_version")
    elif str(recipe_version) != CURRENT_PIPELINE_RECIPE_VERSION:
        mismatch.append(
            f"recipe_version:expected={CURRENT_PIPELINE_RECIPE_VERSION},actual={recipe_version}"
        )

    centering_algorithm = recipe_json.get("astrometric_centering_algorithm")
    if centering_algorithm is None:
        missing.append("missing:astrometric_centering_algorithm")
    elif str(centering_algorithm) != GAIA_WCS_COM_ALGORITHM:
        mismatch.append(
            "astrometric_centering_algorithm:expected="
            f"{GAIA_WCS_COM_ALGORITHM},actual={_fmt(centering_algorithm)}"
        )

    centering_policy = quality_policy.get("astrometric_centering")
    if not isinstance(centering_policy, Mapping):
        missing.append("missing:quality_policy.astrometric_centering")
    else:
        expected_centering_policy = {
            **GAIA_WCS_COM_POLICY,
            "fwhm_header_unit": "arcsec",
        }
        for key, expected in expected_centering_policy.items():
            actual = centering_policy.get(key)
            field_name = f"quality_policy.astrometric_centering.{key}"
            if actual is None:
                missing.append(f"missing:{field_name}")
            elif not _semantic_equal(actual, expected):
                mismatch.append(
                    f"{field_name}:expected={_fmt(expected)},actual={_fmt(actual)}"
                )

    persisted_recipe = recipe_json.get("stage2_recipe")
    if persisted_recipe is not None and str(persisted_recipe) != required_recipe:
        mismatch.append(
            f"stage2_recipe:expected={required_recipe},actual={_fmt(persisted_recipe)}"
        )

    if missing:
        return Stage2RecipeCompatibility(
            required_recipe=required_recipe,
            status=MISSING_PROVENANCE,
            mismatch_reasons=tuple(missing + mismatch),
            compatibility_notes=tuple(notes),
        )
    if mismatch:
        return Stage2RecipeCompatibility(
            required_recipe=required_recipe,
            status=RECIPE_MISMATCH,
            mismatch_reasons=tuple(mismatch),
            compatibility_notes=tuple(notes),
        )
    return Stage2RecipeCompatibility(
        required_recipe=required_recipe,
        status=READY_STAGE3_RECIPE,
        compatibility_notes=tuple(notes),
    )


def _assess_photometry_catalog_recipe_json(
    recipe_json: Mapping[str, Any],
) -> Stage2RecipeCompatibility:
    """Validate the Stage-2-only measurement recipe lineage."""

    required_recipe = STAGE2_RECIPE_PHOTOMETRY_CATALOG_V1
    missing: list[str] = []
    mismatch: list[str] = []
    required_values: tuple[tuple[str, Any, Any], ...] = (
        ("stage2_recipe", recipe_json.get("stage2_recipe"), required_recipe),
        (
            "recipe_version",
            recipe_json.get("recipe_version"),
            CURRENT_PIPELINE_RECIPE_VERSION,
        ),
        ("photometry_estimator", recipe_json.get("photometry_estimator"), "adaptive_ellipse"),
        (
            "aperture_correction_plane_policy",
            recipe_json.get("aperture_correction_plane_policy"),
            "evidence",
        ),
        (
            "random_error_model",
            recipe_json.get("random_error_model"),
            PHYSICAL_APERTURE_ERROR_MODEL,
        ),
        (
            "astrometric_centering_algorithm",
            recipe_json.get("astrometric_centering_algorithm"),
            GAIA_WCS_COM_ALGORITHM,
        ),
        (
            "require_detection_support",
            recipe_json.get("require_detection_support"),
            False,
        ),
        (
            "enable_psf_field_diagnostics",
            recipe_json.get("enable_psf_field_diagnostics"),
            False,
        ),
        (
            "enable_photometric_frame_qc",
            recipe_json.get("enable_photometric_frame_qc"),
            False,
        ),
        ("enable_color_calibration", recipe_json.get("enable_color_calibration"), False),
        ("enable_spatial_ensemble", recipe_json.get("enable_spatial_ensemble"), False),
        (
            "exclude_candidates_from_ensemble",
            recipe_json.get("exclude_candidates_from_ensemble"),
            False,
        ),
        (
            "export_candidate_light_curves",
            recipe_json.get("export_candidate_light_curves"),
            False,
        ),
        ("export_candidate_plots", recipe_json.get("export_candidate_plots"), False),
        (
            "enable_intrinsic_variability_candidates",
            recipe_json.get("enable_intrinsic_variability_candidates"),
            False,
        ),
        (
            "enable_low_amplitude_intrinsic_candidates",
            recipe_json.get("enable_low_amplitude_intrinsic_candidates"),
            False,
        ),
        ("skip_field_report", recipe_json.get("skip_field_report"), True),
        ("skip_object_qc", recipe_json.get("skip_object_qc"), True),
        ("skip_target_resolution", recipe_json.get("skip_target_resolution"), True),
        ("skip_aperture_stability_qc", recipe_json.get("skip_aperture_stability_qc"), True),
        (
            "skip_random_error_validation",
            recipe_json.get("skip_random_error_validation"),
            True,
        ),
        ("target_max_sep_arcsec", recipe_json.get("target_max_sep_arcsec"), -1.0),
        ("export_target_light_curve", recipe_json.get("export_target_light_curve"), False),
    )
    for name, actual, expected in required_values:
        if actual is None:
            missing.append(f"missing:{name}")
        elif not _semantic_equal(actual, expected):
            mismatch.append(f"{name}:expected={_fmt(expected)},actual={_fmt(actual)}")

    catalog_provenance = recipe_json.get("working_catalog_provenance")
    if recipe_json.get("automatic_gaia_catalog") is True or isinstance(
        catalog_provenance, Mapping
    ):
        if not isinstance(catalog_provenance, Mapping) or "magnitude_limit" not in catalog_provenance:
            missing.append("missing:working_catalog_provenance.magnitude_limit")
        elif not _semantic_equal(
            catalog_provenance["magnitude_limit"],
            GAIA_AUTOMATIC_CATALOG_DEFAULT_MAG_LIMIT,
        ):
            mismatch.append(
                "working_catalog_provenance.magnitude_limit:expected="
                f"{_fmt(GAIA_AUTOMATIC_CATALOG_DEFAULT_MAG_LIMIT)},"
                f"actual={_fmt(catalog_provenance['magnitude_limit'])}"
            )

    quality_policy = recipe_json.get("quality_policy")
    if not isinstance(quality_policy, Mapping):
        missing.append("missing:quality_policy")
    else:
        detection_enabled = quality_policy.get("detection_branch_enabled")
        if detection_enabled is None:
            missing.append("missing:quality_policy.detection_branch_enabled")
        elif not _semantic_equal(detection_enabled, True):
            mismatch.append(
                "quality_policy.detection_branch_enabled:expected=true,"
                f"actual={_fmt(detection_enabled)}"
            )
        centering_policy = quality_policy.get("astrometric_centering")
        if not isinstance(centering_policy, Mapping):
            missing.append("missing:quality_policy.astrometric_centering")
        else:
            expected_centering_policy = {
                **GAIA_WCS_COM_POLICY,
                "fwhm_header_unit": "arcsec",
            }
            for key, expected in expected_centering_policy.items():
                actual = centering_policy.get(key)
                field_name = f"quality_policy.astrometric_centering.{key}"
                if actual is None:
                    missing.append(f"missing:{field_name}")
                elif not _semantic_equal(actual, expected):
                    mismatch.append(
                        f"{field_name}:expected={_fmt(expected)},actual={_fmt(actual)}"
                    )

    if missing:
        return Stage2RecipeCompatibility(
            required_recipe=required_recipe,
            status=MISSING_PROVENANCE,
            mismatch_reasons=tuple(missing + mismatch),
        )
    if mismatch:
        return Stage2RecipeCompatibility(
            required_recipe=required_recipe,
            status=RECIPE_MISMATCH,
            mismatch_reasons=tuple(mismatch),
        )
    return Stage2RecipeCompatibility(
        required_recipe=required_recipe,
        status=READY_STAGE2_RECIPE,
    )


def _semantic_equal(actual: Any, expected: Any) -> bool:
    if isinstance(expected, bool):
        return isinstance(actual, bool) and actual is expected
    if isinstance(expected, int) and not isinstance(expected, bool):
        try:
            return int(actual) == expected and float(actual) == float(expected)
        except (TypeError, ValueError):
            return False
    if isinstance(expected, float):
        try:
            return abs(float(actual) - expected) <= 1.0e-12
        except (TypeError, ValueError):
            return False
    return str(actual).strip().casefold() == str(expected).strip().casefold()


def _fmt(value: Any) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    return str(value)
