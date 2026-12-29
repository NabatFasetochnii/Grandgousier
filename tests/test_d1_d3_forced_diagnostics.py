from __future__ import annotations

from dataclasses import dataclass
from types import SimpleNamespace

import pytest

pytest.importorskip("astropy")

from grandgousier.calibration import aperture_zp
from grandgousier.photometry import forced_aperture
from grandgousier.pipeline.runner import _without_candidate_pair_evidence


@dataclass
class _MatchResult:
    candidate_pair_evidence_by_frame: dict
    matched: int = 1


def test_candidate_evidence_serialization_does_not_mutate_caller_result():
    evidence = {7: {"candidate_pairs": [{"left": 1, "right": 2}]}}
    original = _MatchResult(candidate_pair_evidence_by_frame=evidence)

    serialized_view = _without_candidate_pair_evidence(original)

    assert serialized_view is not original
    assert serialized_view.candidate_pair_evidence_by_frame == {}
    assert original.candidate_pair_evidence_by_frame is evidence
    assert original.candidate_pair_evidence_by_frame == evidence


def test_forced_error_diagnostics_are_explicitly_opt_in(monkeypatch, tmp_path):
    monkeypatch.setattr(forced_aperture, "_select_frames", lambda *_args, **_kwargs: [])

    result = forced_aperture.run_forced_aperture_photometry(
        object(),
        catalog_name="catalog",
        frame_ids=[1],
        instrument_unit_id=1,
        dry_run=True,
        reuse_existing=False,
        diagnostics_out_dir=tmp_path,
        diagnose_performance=True,
        include_error_diagnostics=False,
    )

    assert result.error_diagnostics_status == "NOT_REQUESTED"
    assert result.selected_mag_err_median is None
    assert result.physical_mag_err_median is None
    assert result.diagnostics_summary_json is None
    assert result.diagnostics_frames_csv is None
    assert not list(tmp_path.iterdir())


class _ScalarRows:
    def __init__(self, rows):
        self._rows = list(rows)

    def all(self):
        return list(self._rows)


def test_aperture_zp_reads_one_calibration_view_frame_at_a_time(monkeypatch):
    source_cv = SimpleNamespace(
        calibration_version_id=7,
        name="source",
        product_kind="BASE_PHOTOMETRY",
        materialization_kind="FULL_MEASUREMENTS",
    )
    frames = {
        frame_id: SimpleNamespace(frame_id=frame_id, instrument_unit_id=3)
        for frame_id in (1, 2)
    }
    objects = {
        frame_id: SimpleNamespace(object_id=frame_id, ref_mags={"G": 12.0})
        for frame_id in (1, 2)
    }
    rows = {
        frame_id: SimpleNamespace(
            object_id=frame_id,
            frame_id=frame_id,
            mag_inst=10.0,
            mag_err=0.01,
            mag_err_random=0.01,
            flags={"catalog_name": "catalog"},
            x=10.0,
            y=11.0,
            flux=100.0,
            flux_err=1.0,
            mag_err_systematic=None,
            aperture_radius_pix=3.0,
            local_background=2.0,
            local_zp_correction=None,
            centroid_dx_pix=0.0,
            centroid_dy_pix=0.0,
        )
        for frame_id in (1, 2)
    }
    view_calls: list[tuple[int, ...] | None] = []

    class Session:
        def scalar(self, _statement):
            return source_cv

        def get(self, model, object_id):
            if model is aperture_zp.Frame:
                return frames.get(int(object_id))
            return None

        def scalars(self, _statement):
            return _ScalarRows(objects.values())

    monkeypatch.setattr(
        aperture_zp,
        "load_calibration_frame_ids",
        lambda *_args, **_kwargs: [1, 2],
    )

    def load_view(_session, *, frame_ids, **_kwargs):
        view_calls.append(tuple(frame_ids) if frame_ids is not None else None)
        assert frame_ids is not None and len(frame_ids) == 1
        frame_id = int(frame_ids[0])
        return SimpleNamespace(rows=[rows[frame_id]])

    monkeypatch.setattr(aperture_zp, "load_calibration_photometry_view", load_view)

    result = aperture_zp.aperture_zp_calibrate(
        Session(),
        source_calibration_name="source",
        target_calibration_name="target",
        catalog_name="catalog",
        frame_ids=[1, 2],
        min_ref_stars_per_frame=1,
        dry_run=True,
        materialize_measurements=True,
    )

    assert view_calls == [(1,), (2,)]
    assert result.selected_measurements == 2
    assert result.selected_frames == 2
    assert result.frames_with_zp == 2
    assert result.calibrated == 2
