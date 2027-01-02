from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
import numpy as np
from sqlalchemy.dialects import postgresql

from grandgousier.calibration import aperture_correction, aperture_zp
from grandgousier.db.models import CalibrationFrameTerm, CalibrationVersion, Frame, Object


class _ScalarResult:
    def __init__(self, rows):
        self._rows = list(rows)

    def all(self):
        return list(self._rows)


class _MappingResult:
    def __init__(self, rows):
        self._rows = list(rows)

    def mappings(self):
        return self

    def all(self):
        return list(self._rows)


class _CompactSyntheticSession:
    """PostgreSQL-shaped SQL fixture for the public aperture-ZP entry point."""

    def __init__(
        self,
        frame_ids: list[int],
        terms: list[SimpleNamespace],
        *,
        frame_units: dict[int, int] | None = None,
    ):
        self.frame_ids = list(frame_ids)
        self.terms = {int(term.frame_id): term for term in terms}
        self.frame_units = {
            frame_id: int((frame_units or {}).get(frame_id, 7))
            for frame_id in set(self.frame_ids) | set(self.terms)
        }
        self.source_cv = SimpleNamespace(
            calibration_version_id=20,
            name="aperture-source",
            product_kind="APERTURE_CORRECTION",
            materialization_kind="NORMALIZED_TERMS",
        )
        self.base_cv = SimpleNamespace(
            calibration_version_id=10,
            name="base",
            product_kind="BASE_PHOTOMETRY",
            materialization_kind="FULL_MEASUREMENTS",
        )
        self.aperture_cv = SimpleNamespace(
            calibration_version_id=20,
            name="aperture-source",
            product_kind="APERTURE_CORRECTION",
            materialization_kind="NORMALIZED_TERMS",
        )
        self.iteration = SimpleNamespace(calibration_iteration_id=30)
        self.frames = {
            frame_id: SimpleNamespace(
                frame_id=frame_id,
                instrument_unit_id=self.frame_units.get(frame_id, 7),
            )
            for frame_id in set(self.frame_ids) | set(self.terms)
        }
        self.objects = {
            frame_id: SimpleNamespace(
                object_id=frame_id,
                ref_mags={"G": 12.0},
            )
            for frame_id in self.frames
        }
        self.term_statements: list[str] = []
        self.base_statements: list[str] = []
        self.frame_scope_statements: list[str] = []
        self.object_statements: list[str] = []
        self.term_rows_loaded = 0

    def get_bind(self):
        return SimpleNamespace(dialect=SimpleNamespace(name="postgresql"))

    @staticmethod
    def _sql(statement) -> str:
        return str(statement.compile(dialect=postgresql.dialect())).lower()

    @staticmethod
    def _list_parameter(statement) -> set[int] | None:
        params = statement.compile(dialect=postgresql.dialect()).params
        for value in params.values():
            if isinstance(value, (list, tuple, set)):
                return {int(item) for item in value}
        return None

    @staticmethod
    def _named_parameter(statement, name: str) -> int | None:
        params = statement.compile(dialect=postgresql.dialect()).params
        for key, value in params.items():
            if name in key and value is not None:
                return int(value)
        return None

    def scalar(self, statement):
        sql = self._sql(statement)
        if "count(" in sql:
            return 0
        return self.source_cv

    def scalars(self, statement):
        entity = statement.column_descriptions[0].get("entity")
        sql = self._sql(statement)
        selected_ids = self._list_parameter(statement)
        if entity is CalibrationFrameTerm:
            assert "calibration_frame_terms.frame_id in" in sql
            assert "calibration_frame_terms.calibration_iteration_id" in sql
            assert "frames.instrument_unit_id" in sql
            self.term_statements.append(sql)
            candidates = self.terms.values()
            if selected_ids is not None:
                candidates = (
                    term for term in candidates if int(term.frame_id) in selected_ids
                )
            instrument_id = self._named_parameter(statement, "instrument_unit_id")
            terms = [
                term
                for term in candidates
                if instrument_id is None
                or self.frame_units.get(int(term.frame_id)) == instrument_id
            ]
            self.term_rows_loaded += len(terms)
            return _ScalarResult(terms)
        if entity is Object:
            self.object_statements.append(sql)
            assert "objects.object_id in" in sql
            object_ids = selected_ids or set(self.objects)
            return _ScalarResult(
                self.objects[object_id]
                for object_id in object_ids
                if object_id in self.objects
            )

        self.frame_scope_statements.append(sql)
        assert "measurements.calibration_version_id" in sql
        instrument_id = self._named_parameter(statement, "instrument_unit_id")
        frame_ids = [
            frame_id
            for frame_id in self.frame_ids
            if (selected_ids is None or frame_id in selected_ids)
            and (
                instrument_id is None
                or self.frame_units.get(frame_id) == instrument_id
            )
        ]
        return _ScalarResult(sorted(frame_ids))

    def execute(self, statement):
        sql = self._sql(statement)
        self.base_statements.append(sql)
        assert "measurements.calibration_version_id" in sql
        assert "measurements.frame_id in" in sql
        assert "frames.instrument_unit_id" in sql
        selected_ids = self._list_parameter(statement) or set()
        rows = []
        for frame_id in sorted(selected_ids):
            if frame_id not in self.frame_ids:
                continue
            if self.frame_units.get(frame_id) != 7:
                continue
            rows.append(
                {
                    "object_id": frame_id,
                    "frame_id": frame_id,
                    "x": 50.0,
                    "y": 50.0,
                    "mag_inst": 10.0,
                    "mag_err": 0.01,
                    "mag_err_random": 0.01,
                    "catalog_name": "catalog",
                    "saturated_or_near_saturated": False,
                }
            )
        return _MappingResult(rows)

    def get(self, model, identity):
        if model is CalibrationVersion:
            return self.source_cv
        if model is Frame:
            return self.frames.get(int(identity))
        return None

    def flush(self):
        raise AssertionError("dry-run regression fixture must not flush")

    def commit(self):
        raise AssertionError("dry-run regression fixture must not commit")


def _term(
    frame_id: int,
    correction: float = 0.0,
    *,
    accepted: bool = True,
    model_name: str = "constant",
) -> SimpleNamespace:
    details = {"image_width": 100, "image_height": 100}
    if model_name == "plane":
        details.update(
            {
                "pivot_xnorm": 0.0,
                "pivot_ynorm": 0.0,
                "covariance": [[0.0, 0.0, 0.0]] * 3,
            }
        )
    return SimpleNamespace(
        frame_id=frame_id,
        accepted=accepted,
        model_name=model_name,
        coefficient_0=correction,
        coefficient_x=0.0,
        coefficient_y=0.0,
        details=details,
    )


def _install_compact_chain(monkeypatch, session, *, unsupported=False, missing_iteration=False):
    extra = SimpleNamespace(
        calibration_version_id=40,
        product_kind="UNSUPPORTED",
        materialization_kind="FULL_MEASUREMENTS",
    )

    def chain(_session, target):
        if unsupported:
            return [session.base_cv, session.aperture_cv, extra]
        return [session.base_cv, target]

    monkeypatch.setattr(
        "grandgousier.calibration.reconstruction._chain_from_base",
        chain,
    )
    monkeypatch.setattr(
        "grandgousier.calibration.reconstruction._latest_iteration",
        lambda *_args: None if missing_iteration else session.iteration,
    )


def _run_compact(session, *, frame_ids: list[int] | None = None):
    return aperture_zp.aperture_zp_calibrate(
        session,
        source_calibration_name="aperture-source",
        target_calibration_name="target",
        catalog_name="catalog",
        instrument_unit_id=7,
        frame_ids=frame_ids,
        min_ref_stars_per_frame=1,
        dry_run=True,
        materialize_measurements=False,
    )


@pytest.mark.parametrize("frame_count", [20, 200, 1000])
def test_aperture_zp_compact_terms_are_loaded_once_for_selected_scope(
    monkeypatch,
    frame_count,
):
    session = _CompactSyntheticSession(
        list(range(1, frame_count + 1)),
        [_term(frame_id, correction=0.1) for frame_id in range(1, frame_count + 1)],
    )
    _install_compact_chain(monkeypatch, session)

    result = _run_compact(session, frame_ids=list(range(1, frame_count + 1)))

    assert len(session.term_statements) == 1
    assert session.term_rows_loaded == frame_count
    assert len(session.base_statements) == frame_count
    assert result.selected_measurements == frame_count
    assert result.calibrated == frame_count
    assert result.normalized_only_fast_path is True
    assert result.source_read_strategy == "POSTGRESQL_COMPACT_APERTURE_CORRECTION_V3"


def test_aperture_zp_compact_terms_respect_frame_and_instrument_scope(monkeypatch):
    session = _CompactSyntheticSession(
        list(range(1, 9)),
        [_term(frame_id, correction=0.1) for frame_id in range(1, 9)],
        frame_units={8: 99},
    )
    _install_compact_chain(monkeypatch, session)

    result = _run_compact(session, frame_ids=[2, 4, 8])

    assert result.selected_measurements == 2
    assert result.calibrated == 2
    assert session.term_rows_loaded == 2
    assert len(session.term_statements) == 1
    assert len(session.base_statements) == 2
    assert all("frame_id in" in sql for sql in session.term_statements)


@pytest.mark.parametrize(
    ("term", "expected_frame_zp"),
    [
        pytest.param(
            _term(1, correction=0.1, model_name="plane"),
            1.95,
            id="accepted-plane",
        ),
        pytest.param(
            _term(1, correction=0.1, accepted=False, model_name="identity"),
            2.0,
            id="rejected-identity",
        ),
    ],
)
def test_aperture_zp_compact_handles_plane_and_rejected_identity_terms(
    monkeypatch,
    term,
    expected_frame_zp,
):
    session = _CompactSyntheticSession([1, 2], [term])
    _install_compact_chain(monkeypatch, session)

    result = _run_compact(session, frame_ids=[1, 2])

    assert result.frames_with_zp == 2
    assert result.frame_zp_median == pytest.approx(expected_frame_zp)
    assert result.calibrated == 2


def test_aperture_zp_compact_missing_term_keeps_identity_fusion(monkeypatch):
    session = _CompactSyntheticSession([1, 2], [_term(1, correction=0.1)])
    _install_compact_chain(monkeypatch, session)

    result = _run_compact(session, frame_ids=[1, 2])

    assert session.term_rows_loaded == 1
    assert result.frames_with_zp == 2
    assert result.frame_zp_median == pytest.approx(1.95)
    assert result.calibrated == 2


def test_aperture_zp_compact_empty_source_does_not_load_terms(monkeypatch):
    session = _CompactSyntheticSession([], [])
    _install_compact_chain(monkeypatch, session)

    result = _run_compact(session, frame_ids=[99])

    assert result.selected_measurements == 0
    assert result.frames_with_zp == 0
    assert session.term_statements == []
    assert session.base_statements == []


@pytest.mark.parametrize("fallback", ["missing_iteration", "unsupported_chain"])
def test_aperture_zp_compact_falls_back_to_authoritative_view(
    monkeypatch,
    fallback,
):
    session = _CompactSyntheticSession([1, 2], [])
    _install_compact_chain(
        monkeypatch,
        session,
        missing_iteration=fallback == "missing_iteration",
        unsupported=fallback == "unsupported_chain",
    )
    view_calls: list[tuple[int, ...]] = []

    def load_view(_session, *, frame_ids, **_kwargs):
        view_calls.append(tuple(frame_ids))
        frame_id = int(frame_ids[0])
        return SimpleNamespace(
            rows=[
                SimpleNamespace(
                    object_id=frame_id,
                    frame_id=frame_id,
                    mag_inst=10.0,
                    mag_err=0.01,
                    mag_err_random=0.01,
                    flags={"catalog_name": "catalog"},
                    x=50.0,
                    y=50.0,
                )
            ]
        )

    monkeypatch.setattr(aperture_zp, "load_calibration_photometry_view", load_view)

    result = _run_compact(session, frame_ids=[1, 2])

    assert view_calls == [(1,), (2,)]
    assert session.term_statements == []
    assert result.source_read_strategy == "PER_FRAME_CALIBRATION_VIEW_V2"
    assert result.normalized_only_fast_path is False
    assert result.calibrated == 2


class _Clock:
    def __init__(self):
        self.value = 0.0

    def __call__(self):
        current = self.value
        self.value += 0.001
        return current

    def advance(self, seconds: float):
        self.value += float(seconds)


def test_aperture_zp_timings_accumulate_nested_frame_phases(monkeypatch):
    clock = _Clock()
    session = _CompactSyntheticSession(
        [1, 2, 3],
        [_term(frame_id, correction=0.1) for frame_id in (1, 2, 3)],
    )
    _install_compact_chain(monkeypatch, session)
    monkeypatch.setattr(aperture_zp, "perf_counter", clock)

    # Use the fixture's resolved rows while adding deterministic work to each
    # phase; no real PostgreSQL connection is involved.
    monkeypatch.setattr(
        "grandgousier.calibration.reconstruction._chain_from_base",
        lambda *_args, **_kwargs: (
            clock.advance(0.5) or [session.base_cv, session.aperture_cv]
        ),
    )
    monkeypatch.setattr(
        "grandgousier.calibration.reconstruction._latest_iteration",
        lambda *_args, **_kwargs: (
            clock.advance(0.25) or session.iteration
        ),
    )
    original_scalars = session.scalars

    def timed_scalars(statement):
        output = original_scalars(statement)
        entity = statement.column_descriptions[0].get("entity")
        if entity is CalibrationFrameTerm:
            clock.advance(0.7)
        elif entity is Object:
            clock.advance(0.05)
        else:
            clock.advance(0.1)
        return output

    session.scalars = timed_scalars
    original_execute = session.execute

    def timed_execute(statement):
        result = original_execute(statement)
        selected = session._list_parameter(statement) or set()
        frame_id = min(selected) if selected else 0
        clock.advance({1: 0.2, 2: 0.4, 3: 0.8}.get(frame_id, 0.0))
        return result

    session.execute = timed_execute
    original_fuse = aperture_zp._fuse_compact_aperture_correction_rows
    fuse_durations = {1: 0.03, 2: 0.04, 3: 0.05}

    def timed_fuse(rows, **kwargs):
        output = original_fuse(rows, **kwargs)
        if rows:
            clock.advance(fuse_durations[int(rows[0]["frame_id"])])
        return output

    monkeypatch.setattr(aperture_zp, "_fuse_compact_aperture_correction_rows", timed_fuse)
    original_clip = aperture_zp._sigma_clip
    clip_count = 0

    def timed_clip(*args, **kwargs):
        nonlocal clip_count
        clip_count += 1
        output = original_clip(*args, **kwargs)
        clock.advance(0.01 * clip_count)
        return output

    monkeypatch.setattr(aperture_zp, "_sigma_clip", timed_clip)

    result = _run_compact(session, frame_ids=[1, 2, 3])

    assert result.timings_sec["compact_plan"] == pytest.approx(0.75, abs=0.01)
    assert result.timings_sec["compact_term_load"] > 0.7
    assert result.timings_sec["compact_base_query"] > 1.3
    assert result.timings_sec["compact_fused_reconstruction"] > 0.11
    assert result.timings_sec["candidate_selection"] > 0.0
    assert result.timings_sec["frame_zp_fit"] > 0.05
    assert result.timings_sec["finalize_measurements"] > 0.0
    assert result.timings_sec["load_source_measurements"] > (
        result.timings_sec["compact_base_query"]
        + result.timings_sec["compact_fused_reconstruction"]
    )
    assert result.timings_sec["function_total"] > result.timings_sec["load_source_measurements"]


def _correction_model(
    *,
    accepted: bool,
    coefficient: float = 0.1,
    selected_model: str = "constant",
):
    model = aperture_correction._identity_model("synthetic")
    if accepted:
        model.update(
            {
                "accepted": True,
                "selected_model": selected_model,
                "image_width": 32,
                "image_height": 32,
                "coefficients": [coefficient, 0.0, 0.0],
                "n_candidates": 1,
                "n_used": 1,
            }
        )
    return model


def _run_synthetic_aperture_writer(
    monkeypatch,
    tmp_path: Path,
    *,
    materialize_measurements: bool,
    selected_model: str = "constant",
):
    fits = pytest.importorskip("astropy.io.fits")
    raw_path = tmp_path / f"writer-{materialize_measurements}.fits"
    fits.writeto(raw_path, np.ones((32, 32), dtype=float), overwrite=True)
    frame = SimpleNamespace(
        frame_id=1,
        raw_path=str(raw_path),
        exptime=1.0,
        saturation_level_adu=None,
    )
    source_row = SimpleNamespace(
        object_id=101,
        frame_id=1,
        x=10.0,
        y=10.0,
        flux=100.0,
        flux_err=2.0,
        mag_inst=10.0,
        mag_err=0.01,
        mag_err_random=0.01,
        mag_err_systematic=None,
        aperture_radius_pix=3.0,
        local_background=1.0,
        local_zp_correction=None,
        centroid_dx_pix=0.1,
        centroid_dy_pix=-0.1,
        flags={},
    )
    source_cv = SimpleNamespace(calibration_version_id=7, name="source")
    target_cv = SimpleNamespace(
        calibration_version_id=8,
        parameters={},
        notes=None,
    )
    session_calls: list[str] = []
    session = SimpleNamespace(
        scalar=lambda _statement: source_cv,
        flush=lambda: session_calls.append("flush"),
        commit=lambda: session_calls.append("commit"),
    )
    source_loader_calls: list[tuple[int, ...]] = []
    normalized_calls: list[dict] = []
    deleted_calls: list[dict] = []
    upserted_rows: list[list[dict]] = []

    def load_rows(_session, *, frame_ids, **_kwargs):
        source_loader_calls.append(tuple(frame_ids))
        return [source_row], {1: frame}

    monkeypatch.setattr(
        aperture_correction,
        "_load_aperture_source_frame_ids",
        lambda *_args, **_kwargs: [1],
    )
    monkeypatch.setattr(aperture_correction, "_load_aperture_source_rows_scalar", load_rows)
    monkeypatch.setattr(
        aperture_correction,
        "_measure_reference_apertures_batch",
        lambda _data, measurements, **_kwargs: [
            SimpleNamespace(
                mag_inst=float(measurement.mag_inst) + 0.1,
                local_background=0.0,
                flags={},
            )
            for measurement in measurements
        ],
    )
    monkeypatch.setattr(
        aperture_correction,
        "fit_aperture_correction_model",
        lambda _rows, **_kwargs: _correction_model(
            accepted=True,
            selected_model=selected_model,
        ),
    )
    monkeypatch.setattr(
        aperture_correction,
        "_get_or_create_calibration_version",
        lambda *_args, **_kwargs: target_cv,
    )
    monkeypatch.setattr(
        aperture_correction,
        "_delete_existing_target_rows",
        lambda _session, **kwargs: deleted_calls.append(kwargs) or 1,
    )
    monkeypatch.setattr(
        aperture_correction,
        "upsert_measurement_rows",
        lambda _session, rows, **_kwargs: upserted_rows.append(list(rows)) or 1,
    )

    def replace_iteration(_session, **kwargs):
        normalized_calls.append(kwargs)
        return SimpleNamespace(
            calibration_iteration_id=42,
            frame_terms=len(kwargs["frame_terms"]),
            object_terms=0,
        )

    monkeypatch.setattr(aperture_correction, "replace_calibration_iteration", replace_iteration)
    result = aperture_correction.apply_aperture_correction(
        session,
        source_calibration_name="source",
        target_calibration_name="target",
        frame_ids=[1],
        dry_run=False,
        materialize_measurements=materialize_measurements,
        include_context_diagnostics=False,
        min_good_frame_fraction=0.0,
    )
    return (
        result,
        normalized_calls,
        source_loader_calls,
        deleted_calls,
        upserted_rows,
        session_calls,
    )


@pytest.mark.parametrize("materialize_measurements", [False, True])
@pytest.mark.parametrize("selected_model", ["constant", "plane"])
def test_aperture_correction_persists_normalized_terms_for_both_output_modes(
    monkeypatch,
    tmp_path: Path,
    materialize_measurements: bool,
    selected_model: str,
):
    (
        result,
        normalized_calls,
        source_loader_calls,
        deleted_calls,
        upserted_rows,
        session_calls,
    ) = _run_synthetic_aperture_writer(
        monkeypatch,
        tmp_path,
        materialize_measurements=materialize_measurements,
        selected_model=selected_model,
    )

    assert source_loader_calls == [(1,)] * (2 if materialize_measurements else 1)
    assert len(normalized_calls) == 1
    assert normalized_calls[0]["iteration_kind"] == "APERTURE_CORRECTION"
    assert [term.frame_id for term in normalized_calls[0]["frame_terms"]] == [1]
    assert result.normalized_calibration_iteration_id == 42
    assert result.normalized_frame_terms == 1
    assert result.normalized_write_status == (
        "DUAL_WRITTEN" if materialize_measurements else "NORMALIZED_ONLY"
    )
    assert bool(deleted_calls) is materialize_measurements
    assert len(upserted_rows) == (1 if materialize_measurements else 0)
    assert "commit" in session_calls


@pytest.mark.parametrize("selected_model", ["constant", "plane"])
def test_aperture_writer_terms_feed_compact_aperture_zp_reader(
    monkeypatch,
    tmp_path: Path,
    selected_model: str,
):
    result, normalized_calls, *_ = _run_synthetic_aperture_writer(
        monkeypatch,
        tmp_path,
        materialize_measurements=False,
        selected_model=selected_model,
    )
    assert result.normalized_write_status == "NORMALIZED_ONLY"
    written = normalized_calls[0]["frame_terms"][0]
    term = SimpleNamespace(
        frame_id=written.frame_id,
        accepted=written.accepted,
        model_name=written.model_name,
        coefficient_0=written.coefficient_0,
        coefficient_x=written.coefficient_x,
        coefficient_y=written.coefficient_y,
        details=dict(written.details),
    )
    session = _CompactSyntheticSession([1], [term])
    _install_compact_chain(monkeypatch, session)

    zp_result = _run_compact(session, frame_ids=[1])

    assert zp_result.source_read_strategy == "POSTGRESQL_COMPACT_APERTURE_CORRECTION_V3"
    assert zp_result.normalized_only_fast_path is True
    assert zp_result.calibrated == 1
    assert zp_result.frame_zp_median == pytest.approx(1.9)
    assert term.model_name == selected_model


@pytest.mark.parametrize("materialize_measurements", [False, True])
def test_aperture_correction_dry_run_guards_both_output_modes(
    monkeypatch,
    tmp_path: Path,
    materialize_measurements: bool,
):
    fits = pytest.importorskip("astropy.io.fits")
    valid_one = tmp_path / "frame-one.fits"
    valid_two = tmp_path / "frame-two.fits"
    broken = tmp_path / "broken.fits"
    fits.writeto(valid_one, np.ones((32, 32), dtype=float), overwrite=True)
    fits.writeto(valid_two, np.ones((32, 32), dtype=float), overwrite=True)
    broken.write_text("not a FITS file", encoding="ascii")

    frames = {
        1: SimpleNamespace(
            frame_id=1,
            raw_path=str(valid_one),
            exptime=1.0,
            saturation_level_adu=None,
        ),
        2: SimpleNamespace(
            frame_id=2,
            raw_path=str(valid_two),
            exptime=1.0,
            saturation_level_adu=None,
        ),
        3: SimpleNamespace(
            frame_id=3,
            raw_path=str(tmp_path / "missing.fits"),
            exptime=1.0,
            saturation_level_adu=None,
        ),
        4: SimpleNamespace(
            frame_id=4,
            raw_path=str(broken),
            exptime=1.0,
            saturation_level_adu=None,
        ),
    }
    source_rows = {
        1: [
            SimpleNamespace(
                frame_id=1,
                x=10.0,
                y=10.0,
                mag_inst=1.0,
                mag_err=0.01,
                mag_err_random=0.01,
                flags={},
            ),
            SimpleNamespace(
                frame_id=1,
                x=None,
                y=10.0,
                mag_inst=1.0,
                mag_err=0.01,
                mag_err_random=0.01,
                flags={},
            ),
        ],
        2: [
            SimpleNamespace(
                frame_id=2,
                x=10.0,
                y=10.0,
                mag_inst=1.0,
                mag_err=0.01,
                mag_err_random=0.01,
                flags={},
            ),
            SimpleNamespace(
                frame_id=2,
                x=12.0,
                y=12.0,
                mag_inst=1.0,
                mag_err=0.01,
                mag_err_random=0.01,
                flags={},
            ),
        ],
        3: [
            SimpleNamespace(
                frame_id=3,
                x=10.0,
                y=10.0,
                mag_inst=1.0,
                mag_err=0.01,
                mag_err_random=0.01,
                flags={},
            )
        ],
        4: [
            SimpleNamespace(
                frame_id=4,
                x=10.0,
                y=10.0,
                mag_inst=1.0,
                mag_err=0.01,
                mag_err_random=0.01,
                flags={},
            )
        ],
    }
    source_loader_calls: list[tuple[int, ...]] = []
    fit_calls = 0

    def load_rows(_session, *, frame_ids, **_kwargs):
        frame_id = int(frame_ids[0])
        source_loader_calls.append(tuple(frame_ids))
        return source_rows[frame_id], {frame_id: frames[frame_id]}

    def measure(_data, measurements, **_kwargs):
        return [
            SimpleNamespace(
                mag_inst=float(measurement.mag_inst) + 0.1,
                local_background=0.0,
                flags={},
            )
            for measurement in measurements
        ]

    def fit(_rows, **_kwargs):
        nonlocal fit_calls
        fit_calls += 1
        return _correction_model(accepted=fit_calls == 1)

    session = SimpleNamespace(
        scalar=lambda _statement: SimpleNamespace(
            calibration_version_id=7,
            name="source",
        )
    )
    monkeypatch.setattr(
        aperture_correction,
        "_load_aperture_source_frame_ids",
        lambda *_args, **_kwargs: [1, 2, 3, 4],
    )
    monkeypatch.setattr(aperture_correction, "_load_aperture_source_rows_scalar", load_rows)
    monkeypatch.setattr(
        aperture_correction,
        "_measure_reference_apertures_batch",
        measure,
    )
    monkeypatch.setattr(aperture_correction, "fit_aperture_correction_model", fit)
    monkeypatch.setattr(
        aperture_correction,
        "_get_or_create_calibration_version",
        lambda *_args, **_kwargs: pytest.fail("dry-run must not create target calibration"),
    )
    monkeypatch.setattr(
        aperture_correction,
        "replace_calibration_iteration",
        lambda *_args, **_kwargs: pytest.fail("dry-run must not write normalized terms"),
    )

    result = aperture_correction.apply_aperture_correction(
        session,
        source_calibration_name="source",
        target_calibration_name="target",
        frame_ids=[1, 2, 3, 4],
        dry_run=True,
        materialize_measurements=materialize_measurements,
        include_context_diagnostics=False,
        min_good_frame_fraction=0.0,
    )

    expected_reads = 2 if materialize_measurements else 1
    assert source_loader_calls == [(1,), (2,), (3,), (4,)] * expected_reads
    assert fit_calls == 2
    assert result.selected_measurements == 6
    assert result.calibrated == 1
    assert result.copied_identity == 5
    assert result.skipped_missing_file == 1
    assert result.failed_frames == 1
    assert result.frames_with_model == 1
    assert result.frames_with_constant == 1
    assert result.frames_identity_fallback == 3
