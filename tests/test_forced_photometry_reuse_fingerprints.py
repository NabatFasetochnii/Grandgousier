from __future__ import annotations

import pytest

pytest.importorskip("astropy")

from grandgousier.calibration.provenance import calibration_product_fingerprints
from grandgousier.db.models import CalibrationVersion
from grandgousier.photometry.forced_aperture import (
    _get_or_create_calibration_version,
    _immutable_forced_product_reuse_reasons,
)


def _published(
    *,
    params: dict,
    field_id: int = 4,
    series_id: int = 7,
    frame_ids: list[int] | None = None,
) -> CalibrationVersion:
    cv = CalibrationVersion(
        calibration_version_id=41,
        name="raw-test",
        logical_name="raw-test",
        generation_no=1,
        lifecycle_status="COMPLETE_IMMUTABLE",
        model_name="forced_aperture_physical_aperture_v1",
        instrument_unit_id=9,
        field_id=field_id,
        series_id=series_id,
        product_kind="BASE_PHOTOMETRY",
        product_role="BASE",
        materialization_kind="FULL_MEASUREMENTS",
        used_catalogs={"catalog_name": params["catalog_name"]},
        parameters=dict(params),
        pipeline_run_id=999,
        provenance_fingerprint_sha256="f" * 64,
    )
    fingerprints = calibration_product_fingerprints(
        cv,
        frame_ids=frame_ids or [10, 11],
        pipeline_run_id=999,
    )
    cv.definition_fingerprint_sha256 = fingerprints["definition_fingerprint_sha256"]
    cv.input_fingerprint_sha256 = fingerprints["input_fingerprint_sha256"]
    cv.provenance_fingerprint_sha256 = fingerprints["provenance_fingerprint_sha256"]
    return cv


def _reasons(
    published: CalibrationVersion,
    *,
    params: dict,
    field_id: int = 4,
    series_id: int = 7,
    frame_ids: list[int] | None = None,
) -> tuple[str, ...]:
    return _immutable_forced_product_reuse_reasons(
        published,
        calibration_name="raw-test",
        instrument_unit_id=9,
        field_id=field_id,
        series_id=series_id,
        parameters=params,
        frame_ids=frame_ids or [10, 11],
        require_explicit_scope=True,
    )


def test_matching_logical_fingerprints_reuse_even_with_different_pipeline_provenance():
    params = {"catalog_name": "cat", "random_error_model": "physical_aperture_v1"}
    published = _published(params=params)

    assert _reasons(published, params=params) == ()


@pytest.mark.parametrize(
    ("mutation", "expected"),
    [
        (lambda cv: setattr(cv, "definition_fingerprint_sha256", None), "definition_fingerprint_sha256"),
        (lambda cv: setattr(cv, "input_fingerprint_sha256", None), "input_fingerprint_sha256"),
        (
            lambda cv: setattr(cv, "definition_fingerprint_sha256", "0" * 64),
            "definition_fingerprint_sha256",
        ),
        (
            lambda cv: setattr(cv, "input_fingerprint_sha256", "0" * 64),
            "input_fingerprint_sha256",
        ),
    ],
)
def test_missing_or_mismatched_fingerprint_fails_closed(mutation, expected):
    params = {"catalog_name": "cat", "random_error_model": "physical_aperture_v1"}
    published = _published(params=params)
    mutation(published)

    assert expected in _reasons(published, params=params)


def test_changed_definition_or_scope_does_not_match_old_immutable_head():
    old_params = {"catalog_name": "cat", "random_error_model": "physical_aperture_v1"}
    published = _published(params=old_params)

    definition_reasons = _reasons(
        published,
        params={**old_params, "aperture_radius_pix": 4.0},
    )
    scope_reasons = _reasons(published, params=old_params, field_id=5)

    assert "definition_fingerprint_sha256" in definition_reasons
    assert "field_id" in scope_reasons
    assert "definition_fingerprint_sha256" in scope_reasons


class _PendingSession:
    def __init__(self, old: CalibrationVersion):
        self._scalars = [old, old, 1]
        self.added: list[CalibrationVersion] = []
        self.flush_count = 0

    def scalar(self, _statement):
        return self._scalars.pop(0)

    def add(self, value):
        self.added.append(value)

    def flush(self):
        self.flush_count += 1


def test_fingerprint_mismatch_takes_pending_generation_without_mutating_old_head():
    params = {
        "catalog_name": "cat",
        "random_error_model": "physical_aperture_v1",
        "astrometric_centering_algorithm": "gaia_wcs_com_v1",
        "astrometric_centering_policy": {},
    }
    old = _published(params=params)
    old_snapshot = (
        old.name,
        old.lifecycle_status,
        old.definition_fingerprint_sha256,
        old.input_fingerprint_sha256,
    )
    current_params = {**params, "aperture_radius_pix": 4.0}
    assert _reasons(old, params=current_params)

    session = _PendingSession(old)
    pending = _get_or_create_calibration_version(
        session,  # type: ignore[arg-type]
        name="raw-test",
        instrument_unit_id=9,
        parameters=current_params,
        field_id=4,
        series_id=7,
        immutable_generation=True,
        reuse_completed_immutable=False,
    )

    assert pending is not old
    assert pending.name != "raw-test"
    assert pending.logical_name == "raw-test"
    assert pending.lifecycle_status == "MATERIALIZING"
    assert pending.supersedes_calibration_version_id == old.calibration_version_id
    assert (old.name, old.lifecycle_status, old.definition_fingerprint_sha256, old.input_fingerprint_sha256) == old_snapshot
