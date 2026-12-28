from __future__ import annotations

import json
from contextlib import nullcontext
from datetime import UTC, datetime
from inspect import signature
from pathlib import Path
from types import SimpleNamespace

import pytest

from grandgousier import cli
from grandgousier.archive import auto_process, stage1_handoff
from grandgousier.archive.observation_selection import ObservationScienceAction
from grandgousier.astrometry.gaia_wcs_com import GAIA_WCS_COM_ALGORITHM
from grandgousier.catalogs import gaia_query
from grandgousier.db import session as db_session
from grandgousier.interseries import analysis, planning
from grandgousier.orchestration import field_archive
from grandgousier.pipeline import runner
from grandgousier.pipeline.recipe_contracts import stage2_recipe_process_kwargs
from grandgousier.services import field_archive_job
from grandgousier.services.readiness import RuntimeReadinessResult

_SOURCE_ID = "531486745299867905"
_DETECTION_FLAGS = {"WEAK_DETECTION_SUPPORT", "NO_DETECTION_SUPPORT"}


@pytest.fixture
def archive_boundary(monkeypatch, tmp_path):
    """Substitute storage, FITS discovery, and Gaia acquisition, not archive policy."""
    monkeypatch.chdir(tmp_path)  # No checkout-local configuration files.
    root = tmp_path / "processed"
    root.mkdir()
    paths = [root / f"V-{i:02}.fits" for i in range(10)]
    date_obs = datetime(2024, 1, 2, 6, 59, 59, tzinfo=UTC)
    detected = {
        path: SimpleNamespace(
            path=str(path), frame_uid=f"frame-{i}", observation_uid=f"obs-{i}",
            identity_scheme="fixture", native_identity=f"native-{i}",
            observation_identity_status="READY", observation_identity_detail=None,
            date_obs=date_obs, site="KAO", instrument="MASTER", profile_name="MASTER",
            object_name="fixture-field", filter_name="V",
        )
        for i, path in enumerate(paths)
    }
    frame_ids_by_path = {str(path): 100 + i for i, path in enumerate(paths)}
    frame_ids = list(frame_ids_by_path.values())
    series = {
        "series_id": 41, "field_id": 7, "field_name": "fixture-field",
        "instrument_unit_id": 21, "instrument": "MASTER", "filter_name": "V",
        "status": "READY", "time_start": date_obs,
    }
    session = SimpleNamespace(rollback=lambda: None)
    seen = SimpleNamespace(
        resume=False, calls=[], scans=[], indexes=[], configs=[],
        automatic=[], existing=[], summary_flags=[],
    )

    def session_factory(database_url):
        assert database_url is None
        return lambda: nullcontext(session)

    def scan_paths(exact_paths, **_kwargs):
        selected = [Path(path) for path in exact_paths]
        seen.scans.append(selected)
        return [detected[path] for path in selected], [], []

    def index_files(current_session, files, **_kwargs):
        assert current_session is session
        indexed_paths = [item.path for item in files]
        seen.indexes.append(indexed_paths)
        return SimpleNamespace(
            indexed_paths=indexed_paths,
            indexed_frame_ids=[frame_ids_by_path[path] for path in indexed_paths],
            index_results=[{"inserted": len(files), "skipped_existing": 0}],
            failed_files=0,
        )

    def prepare_gaia(current_session, *, field_id, frame_ids, mag_limit, **_kwargs):
        assert current_session is session
        seen.automatic.append((field_id, frame_ids, mag_limit))
        catalog = gaia_query.GaiaWorkingCatalog([{
            "source_id": _SOURCE_ID, "ra": 10.0, "dec": 20.0, "phot_g_mean_mag": 15.0,
        }])
        return catalog, {"status": "DONE", "working_catalog_sources": 1}

    def inspect_existing(current_session, *, catalog_name):
        assert current_session is session
        seen.existing.append(catalog_name)
        return {"status": "DONE", "inserted_or_updated": 1}

    def inspect_pipeline(current_session, config, *, working_catalog=None, **_kwargs):
        assert current_session is session
        assert type(config) is runner.FieldPipelineConfig
        # Exercise the production validation, including exact string target membership.
        runner._validate_working_catalog_request(config, working_catalog)
        source_ids = set(working_catalog.source_ids) if working_catalog is not None else None
        seen.configs.append((config, source_ids))
        result = runner.PipelineRunResult("synthetic", None, "DONE", {"science": "synthetic"})
        result.quality_policy = runner._quality_policy_summary(config, result)
        return result

    def build_summary(current_session, *, reject_flags, **_kwargs):
        assert current_session is session
        seen.summary_flags.append(set(reject_flags))
        return SimpleNamespace(total_points=1, accepted_points=1, rejected_points=0, n_objects=1)

    def unexpected_io(*_args, **_kwargs):
        pytest.fail("unexpected live or downstream I/O")

    real_process = auto_process.process_archive_path
    real_signature = signature(real_process)

    def bind_and_execute(*args, **kwargs):
        real_signature.bind(*args, **kwargs)
        seen.calls.append((args, kwargs))
        return real_process(*args, **kwargs)

    monkeypatch.setattr(cli, "make_session_factory", session_factory)
    monkeypatch.setattr(db_session, "make_session_factory", session_factory)
    monkeypatch.setattr(auto_process, "process_archive_path", bind_and_execute)
    monkeypatch.setattr(auto_process, "scan_archive_paths", scan_paths)
    monkeypatch.setattr(auto_process, "scan_archive_path", lambda *_a, **_k: scan_paths(paths))
    monkeypatch.setattr(auto_process, "discover_fits_files", lambda *_a, **_k: paths)
    monkeypatch.setattr(auto_process, "load_auto_profiles", lambda **_k: {})
    monkeypatch.setattr(auto_process, "index_detected_archive_files", index_files)
    monkeypatch.setattr(
        auto_process, "_series_ids_for_paths", lambda *_a: [41] if seen.resume else []
    )
    monkeypatch.setattr(
        auto_process, "select_persisted_science_frames",
        lambda _session, ids, **_kwargs: SimpleNamespace(
            selected_frame_ids=[] if seen.resume else ids, summary={}, rows=[],
        ),
    )
    monkeypatch.setattr(
        auto_process, "_frame_ids_by_instrument_unit",
        lambda _session, ids: {21: ids} if ids else {},
    )
    monkeypatch.setattr(
        auto_process, "build_field_series",
        lambda *_a, **_k: SimpleNamespace(
            rows=[{"series_id": 41, "status": "READY"}], summary=dict,
            observation_selection_rows=[],
        ),
    )
    monkeypatch.setattr(auto_process, "_frame_ids_by_series_for_paths", lambda *_a: {41: frame_ids})
    monkeypatch.setattr(
        auto_process, "_load_series_for_pipeline",
        lambda _session, ids: [series] if list(ids) == [41] else [],
    )
    monkeypatch.setattr(auto_process, "_prepare_auto_working_catalog", prepare_gaia)
    monkeypatch.setattr(auto_process, "_inspect_existing_catalog", inspect_existing)
    monkeypatch.setattr(auto_process, "run_field_pipeline", inspect_pipeline)
    monkeypatch.setattr(auto_process, "build_light_curve_summary", build_summary)
    monkeypatch.setattr(auto_process, "export_light_curve_summary_json", lambda *_a: None)
    monkeypatch.setattr(gaia_query, "fetch_gaia_working_catalog", unexpected_io)
    monkeypatch.setattr(gaia_query, "query_gaia_for_frames", unexpected_io)
    monkeypatch.setattr(auto_process, "_ensure_reference_photometry_for_series", unexpected_io)
    monkeypatch.setattr(analysis, "analyze_interseries_calibration", unexpected_io)
    return SimpleNamespace(
        root=root, paths=paths, detected=detected, frame_ids=frame_ids, session=session, seen=seen,
    )


@pytest.mark.parametrize("resume", [False, True], ids=["run-new", "resume-incomplete"])
def test_field_archive_execute_binds_recipe_and_reaches_pipeline_config(
    resume, archive_boundary, monkeypatch, tmp_path, capsys,
):
    fixture = archive_boundary
    fixture.seen.resume = resume
    out = tmp_path / "reports"
    job_config = tmp_path / "job.yaml"
    job_config.write_text(
        "field_archive:\n"
        "  field_id: 7\n"
        "  catalog_name: gaia_dr3\n"
        "  stage3_policies: ['V:15']\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        field_archive_job, "check_runtime_readiness",
        lambda **_kwargs: RuntimeReadinessResult("READY", ()),
    )
    monkeypatch.setattr(field_archive_job, "field_archive_advisory_lock", lambda _c: nullcontext())
    monkeypatch.setattr(planning, "build_interseries_plan", lambda *_a, **_k: SimpleNamespace(series=[]))
    monkeypatch.setattr(
        field_archive, "_inspect_batch_db_state",
        lambda *_a, **_k: {
            "status": "INCOMPLETE" if resume else "NEW",
            "indexed_files": 10 if resume else 0,
            "series_ids": [41] if resume else [],
            "resume_series_ids": [41] if resume else [],
        },
    )
    monkeypatch.setattr(field_archive, "_series_ids_by_archive_path", lambda *_a, **_k: {})
    code = cli.main([
        "process-field-archive", "--job-config", str(job_config),
        "--processed-root", str(fixture.root), "--out-root", str(out),
        "--include-date", "2024/01/01", "--execute", "--format", "json",
    ])
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "FAILED_SCIENCE_SELECTION", payload.get(
        "error_message", payload.get("errors")
    )
    assert fixture.seen.calls == [((fixture.session,), {
        "root": str(fixture.root),
        "catalog_name": None,
        "execute": True,
        "instrument_profile": "MASTER",
        "recursive": False,
        "exact_paths": tuple(str(path) for path in fixture.paths),
        "series_ids": None,
        "resume_series_ids": [41] if resume else [],
        "required_field_id": 7,
        "min_frames_per_series": 10,
        "max_field_separation_arcmin": 30.0,
        "max_series_gap_minutes": 60.0,
        "calibration_prefix_template": (
            "grandgousier_m8_{instrument_lower}_{date_yyyymmdd}_{field_name}_"
            "{tube}_{camera}_{filter_name}_s{series_id}_v1"
        ),
        "out_root": out / "stage2" / "field_7" / "exports",
        "manifest_out": out / "stage2" / "field_7" / "manifest.json",
        **stage2_recipe_process_kwargs("stage3_scale_v1"),
    })]
    assert payload["batches"][0]["action"] == ("RESUME_INCOMPLETE" if resume else "RUN_NEW")
    assert payload["batches"][0]["operational_date"] == "2024-01-01"
    assert payload["catalog_name"] == "gaia_dr3"
    assert fixture.seen.automatic == [(7, fixture.frame_ids, 20.0)]
    assert not fixture.seen.existing
    [(config, sources)] = fixture.seen.configs
    assert sources == {_SOURCE_ID}
    assert config.frame_ids == fixture.frame_ids
    assert config.astrometric_centering_algorithm == GAIA_WCS_COM_ALGORITHM
    assert config.photometry_estimator == "adaptive_ellipse"
    assert config.working_catalog_mag_limit == 19.0
    assert config.max_working_sources_per_frame == 2000
    assert config.ensemble_min_ref_stars_per_frame == 20
    assert not config.skip_detection and not config.skip_catalog_frame_match
    assert not config.skip_detection_catalog_match
    assert not runner._effective_require_detection_support(config)
    assert not fixture.seen.summary_flags[0] & _DETECTION_FLAGS
    # Fake storage supplies no selected SCIENCE generation; Stage 3 must not start.
    assert code == 2
    assert not payload["stage3"]


@pytest.mark.parametrize(
    ("catalog_args", "support_args", "requested_support", "target_args"),
    [
        ([], [], None, []),
        ([], ["--require-detection-support"], True, ["--target-source-id", _SOURCE_ID]),
        ([], ["--no-require-detection-support"], False, []),
        (["--catalog-name", "gaia_dr3"], [], None, []),
    ],
    ids=["auto-default", "auto-require", "auto-diagnostic", "explicit-gaia"],
)
def test_direct_archive_cli_preserves_catalog_and_detection_support_intent(
    catalog_args, support_args, requested_support, target_args,
    archive_boundary, tmp_path, capsys,
):
    fixture = archive_boundary
    code = cli.main([
        "process-archive-path", "--path", str(fixture.root), "--out-root", str(tmp_path / "out"),
        "--execute", "--no-file-log", "--format", "json",
        *catalog_args, *support_args, *target_args,
    ])
    payload = json.loads(capsys.readouterr().out)
    assert code == 0, payload["pipeline_results"]
    [((session,), requested)] = fixture.seen.calls
    assert session is fixture.session
    assert requested["enable_detection_branch"] is False
    assert requested["require_detection_support"] is requested_support
    assert requested["catalog_name"] == ("gaia_dr3" if catalog_args else None)
    [(config, sources)] = fixture.seen.configs
    assert config.target_source_id == (_SOURCE_ID if target_args else None)
    assert config.target_object_id is config.target_ra_deg is config.target_dec_deg is None
    assert runner._target_provenance_status(config) == (
        "EXPLICIT_SOURCE_ID" if target_args else "UNRESOLVED_NO_TRUSTED_TARGET_INPUT"
    )
    if catalog_args:
        assert not fixture.seen.automatic
        assert fixture.seen.existing == ["gaia_dr3"]
        assert sources is None
        assert config.skip_detection_catalog_match
    else:
        assert fixture.seen.automatic == [(7, fixture.frame_ids, 20.0)]
        assert not fixture.seen.existing
        assert sources == {_SOURCE_ID}
        assert not config.skip_detection and not config.skip_catalog_frame_match
        assert not config.skip_detection_catalog_match
    policy = payload["pipeline_results"][0]["quality_policy"]
    assert policy["require_detection_support_requested"] is requested_support
    assert policy["require_detection_support_effective"] is bool(requested_support)
    assert fixture.seen.summary_flags[0] & _DETECTION_FLAGS == (
        _DETECTION_FLAGS if requested_support else set()
    )


@pytest.mark.parametrize(
    ("inherited_catalog", "catalog_args", "mode"),
    [
        (None, [], "--execute"),
        ("gaia_dr3", [], "--execute"),
        ("gaia_dr3", ["--catalog-name", "gaia_dr3"], "--execute"),
        ("stored_catalog", [], "--execute"),
        ("gaia_dr3", [], None),
        ("gaia_dr3", [], "--persist-only"),
    ],
    ids=["auto-default", "auto-inherited", "explicit-gaia", "existing-inherited",
         "preflight", "persist-only"],
)
def test_stage1_cli_hands_off_only_selected_products(
    inherited_catalog, catalog_args, mode, archive_boundary, monkeypatch, tmp_path, capsys,
):
    fixture = archive_boundary
    retained = fixture.root / "history.fits"
    fixture.detected[retained] = SimpleNamespace(**{
        **vars(fixture.detected[fixture.paths[0]]),
        "path": str(retained),
        "frame_uid": "frame-history",
        "observation_uid": "obs-history",
        "native_identity": "native-history",
    })
    product_paths = [*fixture.paths, retained]
    products = [
        stage1_handoff.ValidatedStage1Product(
            native_observation_id=fixture.detected[path].native_identity,
            source_observation_uid=None,
            observation_uid=fixture.detected[path].observation_uid,
            execution_status="REDUCED", product_path=path, product_checksum_sha256="1" * 64,
            provenance_path=path.with_suffix(".json"), fingerprint="2" * 64,
            date_obs=fixture.detected[path].date_obs,
            identity_scheme=fixture.detected[path].identity_scheme, instrument="MASTER",
        )
        for path in product_paths
    ]
    evidence = []
    monkeypatch.setattr(stage1_handoff, "load_validated_stage1_products", lambda _path: products)
    monkeypatch.setattr(stage1_handoff, "find_frame_by_locator", lambda *_args: None)
    monkeypatch.setattr(
        stage1_handoff, "plan_file_science_selection",
        lambda _session, candidates, **_kwargs: SimpleNamespace(rows=[
            {
                "raw_path": str(item.path),
                "action": (ObservationScienceAction.ALREADY_REPRESENTED.value
                           if Path(item.path) == retained else ObservationScienceAction.SELECTED.value),
            }
            for item in candidates
        ]),
    )
    monkeypatch.setattr(stage1_handoff, "_validate_executed_stage2", lambda *_args: None)

    def persist(current_session, items, frame_ids):
        assert current_session is fixture.session
        assert [item.product.product_path for item in items] == product_paths
        evidence.append(frame_ids)
        return dict(zip(map(str, fixture.paths), frame_ids, strict=True))

    monkeypatch.setattr(stage1_handoff, "_persist_selected_evidence", persist)
    job_config = tmp_path / "app.yaml"
    if inherited_catalog is not None:
        job_config.write_text(f"field_archive:\n  catalog_name: {inherited_catalog}\n", encoding="utf-8")
    code = cli.main([
        "stage1-handoff", "--execution-report", str(tmp_path / "execution.json"),
        "--report-out", str(tmp_path / "handoff.json"), "--out-root", str(tmp_path / "out"),
        "--format", "json", *(["--config", str(job_config)] if inherited_catalog else []),
        *([mode] if mode else []), *catalog_args,
    ])
    payload = json.loads(capsys.readouterr().out)
    assert code == 0, payload["errors"] or (payload["stage2_result"] or {}).get("pipeline_results")
    assert [item["date_obs"] for item in payload["items"]] == ["2024-01-02T06:59:59+00:00"] * 11
    assert payload["summary"]["already_represented"] == 1
    assert payload["summary"]["stage2_invoked"] is (mode == "--execute")
    if mode != "--execute":
        assert not fixture.seen.calls and not fixture.seen.automatic and not fixture.seen.existing
        assert fixture.seen.scans == [product_paths]
        assert fixture.seen.indexes == (
            [[str(path) for path in fixture.paths]] if mode == "--persist-only" else []
        )
        assert evidence == ([fixture.frame_ids] if mode == "--persist-only" else [])
        return

    [((session,), requested)] = fixture.seen.calls
    assert session is fixture.session
    assert requested["root"] == fixture.root
    assert requested["exact_paths"] == fixture.paths
    assert requested["recursive"] is requested["include_assigned"] is False
    assert fixture.seen.scans == [product_paths, fixture.paths]
    assert evidence == [fixture.frame_ids]
    [(config, sources)] = fixture.seen.configs
    if catalog_args or inherited_catalog == "stored_catalog":
        assert requested["catalog_name"] == (catalog_args[-1] if catalog_args else inherited_catalog)
        assert fixture.seen.existing == [requested["catalog_name"]]
        assert not fixture.seen.automatic
        assert sources is None
        assert config.skip_detection_catalog_match
    else:
        assert requested["catalog_name"] is None
        assert fixture.seen.automatic == [(7, fixture.frame_ids, 20.0)]
        assert not fixture.seen.existing
        assert sources == {_SOURCE_ID}
        assert not config.skip_detection and not config.skip_catalog_frame_match
        assert not config.skip_detection_catalog_match
        policy = payload["stage2_result"]["pipeline_results"][0]["quality_policy"]
        assert policy["require_detection_support_requested"] is None
        assert policy["require_detection_support_effective"] is False
        assert not fixture.seen.summary_flags[0] & _DETECTION_FLAGS
