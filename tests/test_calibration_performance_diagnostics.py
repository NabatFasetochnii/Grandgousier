import inspect
import json
from types import SimpleNamespace

import numpy as np
import pytest

from grandgousier.calibration import aperture_correction
from grandgousier.calibration.aperture_correction import (
    ApertureCorrectionResult,
    apply_aperture_correction,
    export_aperture_correction_diagnostics,
)
from grandgousier.calibration.color_calibration import (
    ColorCalibrationApplyResult,
    apply_color_calibration,
    compute_color_calibration_diagnostics,
)


def test_calibration_apply_results_expose_optional_performance_telemetry():
    aperture = ApertureCorrectionResult()
    assert aperture.performance_diagnostics_enabled is False
    assert aperture.timings_sec == {}
    assert aperture.throughput == {}

    color = ColorCalibrationApplyResult(
        source_calibration_name="source",
        target_calibration_name="target",
        series_id=None,
        identity_catalog_name="identity",
        reference_catalog_name="reference",
        reference_band="i",
        color_index="r-i",
    )
    assert color.performance_diagnostics_enabled is False
    assert color.timings_sec == {}
    assert color.throughput == {}


def test_calibration_functions_expose_diagnostic_switches_without_changing_defaults():
    aperture_parameter = inspect.signature(apply_aperture_correction).parameters["diagnose_performance"]
    color_parameter = inspect.signature(apply_color_calibration).parameters["diagnose_performance"]
    timing_sink = inspect.signature(compute_color_calibration_diagnostics).parameters["_performance_timings"]

    assert aperture_parameter.default is False
    assert color_parameter.default is False
    assert timing_sink.default is None


def test_calibration_performance_cli_switches_parse():
    pytest.importorskip("astropy")
    from grandgousier.cli import build_parser

    parser = build_parser()

    pipeline = parser.parse_args(
        [
            "run-field-pipeline",
            "--catalog-name",
            "catalog",
            "--calibration-prefix",
            "test",
            "--diagnose-calibration-performance",
        ]
    )
    assert pipeline.diagnose_calibration_performance is True

    archive = parser.parse_args(
        ["process-archive-path", "--path", ".", "--diagnose-calibration-performance"]
    )
    assert archive.diagnose_calibration_performance is True

    direct_color = parser.parse_args(
        [
            "apply-color-calibration",
            "--source-calibration-name",
            "source",
            "--target-calibration-name",
            "target",
            "--reference-catalog-name",
            "reference",
            "--reference-band",
            "i",
            "--color-index",
            "r-i",
            "--diagnose-performance",
        ]
    )
    assert direct_color.diagnose_performance is True


def test_process_archive_path_accepts_and_forwards_calibration_performance_diagnostics():
    import ast
    from pathlib import Path

    path = Path(__file__).parents[1] / "grandgousier" / "archive" / "auto_process.py"
    source = path.read_text(encoding="utf-8")
    module = ast.parse(source)
    function = next(
        node
        for node in module.body
        if isinstance(node, ast.FunctionDef) and node.name == "process_archive_path"
    )
    kwonly = {arg.arg: default for arg, default in zip(function.args.kwonlyargs, function.args.kw_defaults)}
    assert "calibration_performance_diagnostics" in kwonly
    assert isinstance(kwonly["calibration_performance_diagnostics"], ast.Constant)
    assert kwonly["calibration_performance_diagnostics"].value is False
    assert "calibration_performance_diagnostics=calibration_performance_diagnostics" in source


def test_aperture_catalog_control_skips_context_but_keeps_model_and_summary(monkeypatch, tmp_path):
    fits = pytest.importorskip("astropy.io.fits")
    raw_path = tmp_path / "frame.fits"
    fits.writeto(raw_path, np.ones((32, 32), dtype=float), overwrite=True)

    frame = SimpleNamespace(
        frame_id=1,
        raw_path=str(raw_path),
        exptime=1.0,
        saturation_level_adu=None,
    )
    measurement = SimpleNamespace(
        frame_id=1,
        x=10.0,
        y=10.0,
        mag_inst=1.0,
        mag_err=0.01,
        mag_err_random=0.01,
        flags={},
    )
    source_cv = SimpleNamespace(calibration_version_id=7, name="source")
    session = SimpleNamespace(
        scalar=lambda _statement: source_cv,
    )
    monkeypatch.setattr(
        aperture_correction,
        "_load_aperture_source_rows_scalar",
        lambda *_args, **_kwargs: ([measurement], {1: frame}),
    )
    monkeypatch.setattr(
        aperture_correction,
        "_measure_reference_apertures_batch",
        lambda *_args, **_kwargs: [
            SimpleNamespace(mag_inst=1.1, local_background=0.0, flags={})
        ],
    )

    fit_rows = []
    model = aperture_correction._identity_model("test")
    model.update(
        {
            "accepted": True,
            "selected_model": "constant",
            "selection_reason": "test",
            "fallback_reason": None,
            "n_candidates": 1,
            "n_used": 1,
            "image_width": 32,
            "image_height": 32,
            "coefficients": [0.1, 0.0, 0.0],
            "covariance": [[0.001, 0.0, 0.0], [0.0, 0.0, 0.0], [0.0, 0.0, 0.0]],
            "correction_median": 0.1,
            "correction_mad": 0.0,
            "residual_rms": 0.0,
            "residual_mad": 0.0,
            "residual_robust_sigma": 0.0,
            "max_abs_spatial_deviation": 0.0,
            "max_abs_predicted_correction": 0.1,
            "model_error_median": 0.01,
            "differential_error_median": 0.0,
        }
    )

    def fake_fit(rows, **_kwargs):
        fit_rows.extend(rows)
        return model

    monkeypatch.setattr(aperture_correction, "fit_aperture_correction_model", fake_fit)

    def fail_context(*_args, **_kwargs):
        pytest.fail("aperture context diagnostics must not run when disabled")

    for name in (
        "estimate_psf_shape",
        "build_frame_aperture_context",
        "analyze_aperture_frame_context",
        "export_aperture_context_diagnostics",
    ):
        monkeypatch.setattr(aperture_correction, name, fail_context)

    result = apply_aperture_correction(
        session,
        source_calibration_name="source",
        target_calibration_name="target",
        frame_ids=[1],
        dry_run=True,
        materialize_measurements=False,
        diagnose_performance=True,
        include_context_diagnostics=False,
    )

    assert fit_rows == [{"x": 10.0, "y": 10.0, "delta": pytest.approx(0.1)}]
    assert result.quality_gate_passed is True
    assert result.context_analysis_status == "NOT_REQUESTED"
    assert result.context_analysis == {"status": "NOT_REQUESTED"}
    assert result.context_frames_with_psf_shape is None
    assert result.context_plane_frames_with_psf_shape is None
    assert result.context_frames_with_header_fwhm is None
    assert result.context_plane_candidate_frames is None
    assert result.diagnostics_context_plot_png is None
    assert "psf_shape" not in result.timings_sec
    assert "frame_context_build" not in result.timings_sec

    summary_path, _frames_path = export_aperture_correction_diagnostics(
        result,
        [],
        context_analysis=result.context_analysis,
        frame_contexts=[],
        out_dir=tmp_path,
    )
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    assert summary["summary"]["context_analysis_status"] == "NOT_REQUESTED"
    assert summary["summary"]["context_frames_with_psf_shape"] is None
    assert summary["context_analysis"] == {"status": "NOT_REQUESTED"}
    assert summary["frame_contexts"] == []
