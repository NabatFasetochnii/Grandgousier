import pytest

pytest.importorskip("astropy")

from grandgousier.calibration.provenance import calibration_product_fingerprints
from grandgousier.db.models import CalibrationVersion
from grandgousier.photometry.forced_aperture import (
    _get_or_create_calibration_version,
    _immutable_forced_product_reuse_reasons,
    _existing_measurement_counts_bulk,
    _measurement_scope_counts_are_complete,
    _select_frame_link_counts_bulk,
    _select_frame_links_bulk,
)


class _FakeMappingResult:
    def __init__(self, rows):
        self._rows = rows
        self._offset = 0

    def mappings(self):
        return self

    def fetchmany(self, size):
        start = self._offset
        self._offset += int(size)
        return list(self._rows[start : self._offset])


class _FakeSession:
    def __init__(self, result_sets):
        self._result_sets = list(result_sets)
        self.execute_calls = 0

    def execute(self, statement):
        del statement
        rows = self._result_sets[self.execute_calls]
        self.execute_calls += 1
        return _FakeMappingResult(rows)


def _published_forced_base(
    *,
    parameters: dict | None = None,
    frame_ids: list[int] | None = None,
) -> CalibrationVersion:
    cv = CalibrationVersion(
        calibration_version_id=42,
        name="forced-logical",
        logical_name="forced-logical",
        generation_no=1,
        lifecycle_status="COMPLETE_IMMUTABLE",
        model_name="forced_aperture_physical_aperture_v1",
        instrument_unit_id=7,
        field_id=2,
        series_id=3,
        pipeline_run_id=99,
        product_kind="BASE_PHOTOMETRY",
        product_role="BASE",
        materialization_kind="FULL_MEASUREMENTS",
        used_catalogs={"catalog_name": "cat"},
        parameters=parameters or {
            "catalog_name": "cat",
            "random_error_model": "physical_aperture_v1",
            "photometry_estimator": "adaptive_ellipse",
        },
    )
    fingerprints = calibration_product_fingerprints(
        cv,
        frame_ids=frame_ids or [1, 2],
        pipeline_run_id=99,
    )
    cv.definition_fingerprint_sha256 = fingerprints["definition_fingerprint_sha256"]
    cv.input_fingerprint_sha256 = fingerprints["input_fingerprint_sha256"]
    cv.provenance_fingerprint_sha256 = fingerprints["provenance_fingerprint_sha256"]
    return cv


def test_immutable_reuse_requires_same_scope_and_logical_fingerprints():
    published = _published_forced_base()

    assert _immutable_forced_product_reuse_reasons(
        published,
        calibration_name="forced-logical",
        instrument_unit_id=7,
        field_id=2,
        series_id=3,
        parameters=dict(published.parameters),
        frame_ids=[2, 1],
    ) == ()

    changed_scope = _immutable_forced_product_reuse_reasons(
        published,
        calibration_name="forced-logical",
        instrument_unit_id=7,
        field_id=2,
        series_id=3,
        parameters=dict(published.parameters),
        frame_ids=[1, 3],
    )
    assert "input_fingerprint_sha256" in changed_scope


@pytest.mark.parametrize(
    "mutation",
    ["missing_logical_fingerprint", "changed_parameters", "changed_catalog"],
)
def test_immutable_reuse_fails_closed_for_missing_or_mismatched_provenance(mutation):
    published = _published_forced_base()
    parameters = dict(published.parameters)
    if mutation == "missing_logical_fingerprint":
        published.input_fingerprint_sha256 = None
    elif mutation == "changed_parameters":
        parameters["photometry_estimator"] = "circular"
    else:
        parameters["catalog_name"] = "other-cat"

    reasons = _immutable_forced_product_reuse_reasons(
        published,
        calibration_name="forced-logical",
        instrument_unit_id=7,
        field_id=2,
        series_id=3,
        parameters=parameters,
        frame_ids=[1, 2],
    )
    assert reasons


class _GenerationSession:
    def __init__(self, current):
        self._scalars = [current, current, 1]
        self.added = []
        self.flush_count = 0

    def scalar(self, _statement):
        return self._scalars.pop(0)

    def add(self, value):
        self.added.append(value)

    def flush(self):
        self.flush_count += 1


def test_provenance_mismatch_routes_to_new_immutable_generation():
    current = _published_forced_base()
    session = _GenerationSession(current)

    new = _get_or_create_calibration_version(
        session,  # type: ignore[arg-type]
        name="forced-logical",
        instrument_unit_id=7,
        parameters=dict(current.parameters),
        immutable_generation=True,
        reuse_completed_immutable=False,
    )

    assert new is not current
    assert new.lifecycle_status == "MATERIALIZING"
    assert new.supersedes_calibration_version_id == current.calibration_version_id
    assert current.lifecycle_status == "COMPLETE_IMMUTABLE"


def test_bulk_frame_link_prefetch_preserves_per_frame_limit_and_source_identity():
    link_rows = [
        {
            "frame_catalog_link_id": 10,
            "frame_id": 1,
            "catalog_source_id": 100,
            "x": 11.0,
            "y": 12.0,
        },
        {
            "frame_catalog_link_id": 11,
            "frame_id": 1,
            "catalog_source_id": 101,
            "x": 13.0,
            "y": 14.0,
        },
        {
            "frame_catalog_link_id": 20,
            "frame_id": 2,
            "catalog_source_id": 100,
            "x": 21.0,
            "y": 22.0,
        },
    ]
    source_rows = [
        {
            "catalog_source_id": 100,
            "catalog_name": "cat",
            "source_id": "A",
            "ra_deg": 1.0,
            "dec_deg": 2.0,
            "epoch": None,
            "pmra_masyr": None,
            "pmdec_masyr": None,
            "ref_mags": {"V": 12.3},
            "colors": {"B-V": 0.4},
        }
    ]
    session = _FakeSession([link_rows[:2], source_rows, link_rows[2:], source_rows])

    grouped = _select_frame_links_bulk(
        session,
        frame_ids=[1, 2],
        catalog_name="cat",
        limit_per_frame=1,
    )

    assert session.execute_calls == 4
    assert [item[0].frame_catalog_link_id for item in grouped[1]] == [10]
    assert [item[0].frame_catalog_link_id for item in grouped[2]] == [20]
    assert grouped[1][0][1] is grouped[2][0][1]
    assert grouped[1][0][1].source_id == "A"
    assert grouped[2][0][1].source_id == "A"
    assert grouped[1][0][1].ref_mags == {"V": 12.3}


def test_bulk_reuse_counts_preserve_per_frame_limit_and_completeness():
    session = _FakeSession(
        [
            [
                {"frame_id": 1, "n_links": 12},
                {"frame_id": 2, "n_links": 3},
            ],
            [
                {"frame_id": 1, "n_measurements": 5},
                {"frame_id": 2, "n_measurements": 3},
            ],
        ]
    )

    required = _select_frame_link_counts_bulk(
        session,
        frame_ids=[1, 2, 3],
        catalog_name="cat",
        limit_per_frame=5,
    )
    existing = _existing_measurement_counts_bulk(
        session,
        calibration_version_id=7,
        frame_ids=[1, 2, 3],
    )

    assert session.execute_calls == 2
    assert required == {1: 5, 2: 3}
    assert existing == {1: 5, 2: 3}
    assert _measurement_scope_counts_are_complete(
        frame_ids=[1, 2, 3],
        required_link_counts=required,
        existing_measurement_counts=existing,
    )


def test_bulk_reuse_counts_detect_incomplete_frame():
    assert not _measurement_scope_counts_are_complete(
        frame_ids=[1, 2],
        required_link_counts={1: 5, 2: 4},
        existing_measurement_counts={1: 5, 2: 3},
    )
