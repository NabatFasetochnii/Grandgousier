from __future__ import annotations

import re
from contextlib import nullcontext
from dataclasses import replace
from types import SimpleNamespace

import numpy as np
import pytest
from astropy.io import fits
from astropy.wcs import WCS

from grandgousier.archive import auto_process
from grandgousier.catalogs import frame_match, gaia_query
from grandgousier.db.models import DetectionRun, DetectionRunFrame
from grandgousier.photometry import forced_aperture, source_detection
from grandgousier.pipeline import runner
from grandgousier.pipeline.recipe_contracts import stage2_recipe_process_kwargs
from grandgousier.quality import detection_catalog_qc

_FRAME_ID = 7
_FIELD_ID = 44
_SERIES_ID = 17
_UNIT_ID = 4
_RUN_IDS = {"SOURCE_DETECTION": 11, "CATALOG_MATCH": 22}
_CROWDED = "9007199254740993"
_ISOLATED = "9007199254740994"
_NEIGHBOR = "9007199254741093"
_SCALE = 0.65
_INJECTED = 10_000.0


class _Rows:
    def __init__(self, rows):
        self.rows = rows
        self._offset = 0

    def all(self):
        return self.rows

    def mappings(self):
        return self

    def fetchmany(self, size):
        start = self._offset
        self._offset += int(size)
        return self.rows[start:self._offset]


class _Storage:
    """Only the in-memory rows needed by this one-frame test; no engine or connection."""

    no_autoflush = nullcontext()

    def __init__(self, frame):
        self.frame = frame
        self.runs = {}
        self.run_frames = {}
        self.sources = {}
        self.links = []
        self.detections = {}
        self.matches = []
        self.measurements = []

    def add(self, row):
        if isinstance(row, DetectionRun):
            row.detection_run_id = _RUN_IDS[row.run_kind]
            self.runs[row.detection_run_id] = row
        else:
            assert isinstance(row, DetectionRunFrame)
            assert row.frame_id == _FRAME_ID and row.status == "DONE"
            row.detection_run_frame_id = 100 + row.detection_run_id
            self.run_frames[row.detection_run_frame_id] = row

    def flush(self):
        pass

    def commit(self):
        pass

    def rollback(self):
        pass

    def scalars(self, stmt):
        assert stmt.compile().params["frame_id_1"] == [_FRAME_ID]
        return _Rows([self.frame])

    def execute(self, stmt):
        columns = tuple(stmt.selected_columns.keys())
        binds = stmt.compile().params
        if "catalog_match_run_id" in columns:
            assert binds["detection_run_id_1"] == _RUN_IDS["CATALOG_MATCH"]
            assert binds["detection_run_id_2"] == _RUN_IDS["SOURCE_DETECTION"]
            assert binds["frame_id_1"] == [_FRAME_ID]
            rows = []
            for match in self.matches:
                det = self.detections[match["source_detection_id"]]
                rows.append({
                    **det,
                    "catalog_source_id": match["catalog_source_id"],
                    "match_status": match["match_status"],
                    "source_id": self.sources[match["catalog_source_id"]]["source_id"],
                    "source_detection_run_id": self.run_frames[
                        det["detection_run_frame_id"]
                    ].detection_run_id,
                    "catalog_match_run_id": self.run_frames[
                        match["detection_run_frame_id"]
                    ].detection_run_id,
                })
            return _Rows(rows)
        if "source_detection_id" in columns:
            assert binds["detection_run_id_1"] == _RUN_IDS["SOURCE_DETECTION"]
            assert binds["frame_id_1"] in (_FRAME_ID, [_FRAME_ID])
            return _Rows(list(self.detections.values()))
        if columns == ("catalog_source_id", "object_id"):
            return _Rows([])
        if "object_id" in columns:  # Gaia promotion checks for existing associations.
            assert not self.sources
            return _Rows([])
        if "frame_catalog_link_id" in columns:
            return _Rows(self.links)
        if "frame_id" in columns and "source_id" in columns:
            return _Rows([{**link, **self.sources[link["catalog_source_id"]]} for link in self.links])
        if columns == ("catalog_source_id", "ra_deg", "dec_deg", "ref_mags"):
            return _Rows([
                SimpleNamespace(_mapping=self.sources[key]) for key in binds["catalog_source_id_1"]
            ])
        assert "epoch" in columns and "source_id" in columns, columns
        return _Rows([self.sources[key] for key in binds["catalog_source_id_1"]])

    def store_detections(self, rows, **_kwargs):
        for i, row in enumerate(rows, start=300):
            frame_run = self.run_frames[row["detection_run_frame_id"]]
            self.detections[i] = {
                **row,
                "source_detection_id": i,
                "frame_id": frame_run.frame_id,
                "algorithm": self.runs[frame_run.detection_run_id].algorithm,
            }
        return 1

    def store_sources(self, rows):
        for i, row in enumerate(rows, start=500):
            self.sources[i] = {**row, "catalog_source_id": i}
        return {row["source_id"]: key for key, row in self.sources.items()}

    def store_links(self, rows, **_kwargs):
        self.links.extend({**row, "frame_catalog_link_id": i} for i, row in enumerate(rows, 700))
        return 1


def _install_storage(monkeypatch, frame):
    def append_rows(out, rows):
        out.extend(rows)
        return 1

    monkeypatch.setattr(source_detection, "_insert_source_detections", _Storage.store_detections)
    monkeypatch.setattr(gaia_query, "_upsert_selected_gaia_catalog_sources", _Storage.store_sources)
    monkeypatch.setattr(frame_match, "_upsert_frame_catalog_links", _Storage.store_links)
    monkeypatch.setattr(
        detection_catalog_qc, "_upsert_detection_catalog_matches",
        lambda db, rows, **_kwargs: append_rows(db.matches, rows),
    )
    monkeypatch.setattr(detection_catalog_qc, "_upsert_frame_qc", lambda *_args: None)
    monkeypatch.setattr(
        forced_aperture, "_get_or_create_calibration_version",
        lambda *_args, **_kwargs: SimpleNamespace(calibration_version_id=91),
    )
    monkeypatch.setattr(forced_aperture, "_existing_calibration_measurement_count", lambda *_a, **_k: 0)
    monkeypatch.setattr(
        forced_aperture, "_get_or_create_object_id",
        lambda _db, source, **_kwargs: source.catalog_source_id + 1000,
    )
    monkeypatch.setattr(
        forced_aperture, "upsert_measurement_rows",
        lambda db, rows, **_kwargs: append_rows(db.measurements, rows),
    )
    return _Storage(frame)


class _Tap:
    def __init__(self, rows):
        self.rows = rows
        self.calls = []

    async def launch_job_async(self, query, *, maxrec, dump_to_file, output_format):
        self.calls.append((query, maxrec, dump_to_file))
        predicate = re.search(r"phot_g_mean_mag\s*<=\s*([0-9.]+)", query, re.IGNORECASE)
        rows = [
            gaia_query._TapCsvRow(row)
            for row in self.rows
            if predicate is None or (
                row["phot_g_mean_mag"] is not None
                and row["phot_g_mean_mag"] <= float(predicate[1])
            )
        ]
        return gaia_query._StaticTapJob(gaia_query._TapResponse(rows, output_format, True, "OK"))


def _scene(path, *, n_bright, neighbor_g):
    header = fits.Header({
        "CTYPE1": "RA---TAN", "CTYPE2": "DEC--TAN",
        "CRPIX1": 81.0, "CRPIX2": 81.0, "CRVAL1": 10.0, "CRVAL2": 22.0,
        "CDELT1": -_SCALE / 3600.0, "CDELT2": _SCALE / 3600.0,
        "FWHM": 2.0,
    })
    wcs = WCS(header)
    data = np.full((160, 160), 100.0)
    # Symmetric 80-unit compact profile. Bilinear translation injects an exact
    # (+1/4, -1/4) first moment and conserves total flux over the finite support.
    star = np.array([
        [0, 0, 4, 0, 0],
        [0, 2, 8, 2, 0],
        [4, 8, 24, 8, 4],
        [0, 2, 8, 2, 0],
        [0, 0, 4, 0, 0],
    ]) / 80.0
    rows = []
    grid = [(x, y) for y in (30, 60, 90, 120) for x in (30, 54, 78, 102, 126)]
    ids = [str(int(_CROWDED) + i) for i in range(n_bright)]

    def inject(source_id, x, y, *, g, flux, wcs_offset):
        for x_shift, y_shift, weight in ((0, 0, 9), (1, 0, 3), (0, -1, 3), (1, -1, 1)):
            x0, y0 = x + x_shift - 2, y + y_shift - 2
            data[y0:y0 + 5, x0:x0 + 5] += flux * weight / 16 * star
        ra, dec = wcs.pixel_to_world_values(x + wcs_offset[0], y + wcs_offset[1])
        rows.append({
            "source_id": int(source_id), "ra": float(ra), "dec": float(dec),
            "phot_g_mean_mag": g,
        })

    for index, (source_id, (x, y)) in enumerate(zip(ids, grid[:n_bright], strict=True)):
        inject(
            source_id, x, y, g=19.0 if source_id == _ISOLATED else 15.0, flux=_INJECTED,
            wcs_offset=(-0.625, 0.25) if index < 2 else (-0.25, 0.0),
        )
    inject(_NEIGHBOR, 37, 30, g=neighbor_g, flux=2500.0, wcs_offset=(-0.625, 0.25))
    fits.PrimaryHDU(data=data, header=header).writeto(path)
    return data, rows, set(ids)


def _install_archive_storage(monkeypatch, path):
    series = {
        "series_id": _SERIES_ID, "field_id": _FIELD_ID, "instrument_unit_id": _UNIT_ID,
        "field_name": "synthetic", "instrument": "MASTER", "filter_name": "V",
        "status": "READY", "frame_ids": [_FRAME_ID],
    }
    source = SimpleNamespace(path=str(path), profile_name="MASTER")
    indexed = SimpleNamespace(
        indexed_paths=[str(path)], indexed_frame_ids=[_FRAME_ID], index_results=[], failed_files=0,
    )
    monkeypatch.setattr(auto_process, "scan_archive_paths", lambda *_a, **_k: ([source], [], []))
    monkeypatch.setattr(auto_process, "load_auto_profiles", lambda **_kw: {})
    monkeypatch.setattr(auto_process, "index_detected_archive_files", lambda *_a, **_k: indexed)
    monkeypatch.setattr(auto_process, "_series_ids_for_paths", lambda *_args: [_SERIES_ID])
    monkeypatch.setattr(auto_process, "_frame_ids_by_series_for_paths",
                        lambda *_args: {_SERIES_ID: [_FRAME_ID]})
    monkeypatch.setattr(auto_process, "_load_series_for_pipeline", lambda *_args: [series])
    monkeypatch.setattr(runner, "load_series_selection", lambda *_args: series)


@pytest.mark.parametrize(
    ("n_bright", "neighbor_g", "tap_limit"),
    [(20, 20.5, None), (1, None, None), (1, 20.5, 19.0)],
    ids=["local-com-and-frame-shift", "unknown-g-wcs", "explicit-tap-limit-wcs"],
)
def test_recipe_gaia_tap_through_real_forced_measurement(
    monkeypatch, tmp_path, n_bright, neighbor_g, tap_limit,
):
    path = tmp_path / "synthetic.fits"
    data, rows, expected_ids = _scene(path, n_bright=n_bright, neighbor_g=neighbor_g)
    frame = SimpleNamespace(
        frame_id=_FRAME_ID, raw_path=str(path), exptime=10.0, airmass=1.0, gain=1.0,
        read_noise=2.0, header_json=dict(fits.getheader(path)), quality_flags={},
        instrument_unit=SimpleNamespace(pixel_scale_arcsec=_SCALE, saturation_level_adu=50_000.0),
    )
    storage = _install_storage(monkeypatch, frame)
    _install_archive_storage(monkeypatch, path)
    tap = _Tap(rows)
    monkeypatch.setattr(gaia_query, "_build_gaia_working_catalog_providers",
                        lambda _timeout: [gaia_query._GaiaTapProvider("synthetic", tap)])
    outcomes = []

    def run_raw_only(db, config, **kwargs):
        # Preserve the archive-built Gaia/detection/centering settings. Only
        # remove unrelated checks, downstream science, and artifact persistence.
        assert config.working_catalog_mag_limit == 19.0
        assert config.max_working_sources_per_frame == 2000
        assert config.photometry_estimator == "adaptive_ellipse"
        assert not config.skip_detection and not config.skip_detection_catalog_match
        assert not config.skip_catalog_frame_match
        raw_config = replace(
            config, record_run=False, skip_wcs=True, run_pre_photometry_qc=False,
            enable_psf_field_diagnostics=False, skip_aperture_correction=True,
            skip_aperture_zp=True, skip_ensemble=True, skip_object_qc=True, skip_field_report=True,
            replace_frame_catalog_links=False, replace_detections=False, replace_detection_matches=False,
        )
        outcome = runner.run_field_pipeline(db, raw_config, **kwargs)
        outcomes.append(outcome)
        return outcome

    monkeypatch.setattr(auto_process, "run_field_pipeline", run_raw_only)
    centers = []
    real_measure = forced_aperture.measure_one_source

    def observe_measure(image, *, x, y, **kwargs):
        centers.append((x, y))
        return real_measure(image, x=x, y=y, **kwargs)

    monkeypatch.setattr(forced_aperture, "measure_one_source", observe_measure)
    result = auto_process.process_archive_path(
        storage, root=tmp_path, exact_paths=[path], execute=True, series_ids=[_SERIES_ID],
        required_field_id=_FIELD_ID, out_root="", no_file_log=True, auto_reference_photometry=False,
        make_light_curve_summary=False, **stage2_recipe_process_kwargs("stage3_scale_v1"),
        # Pass None explicitly so this case continues to exercise the
        # low-level unbounded API contract rather than the automatic G20 default.
        auto_catalog_mag_limit=tap_limit,
    )
    assert len(outcomes) == 1, result.pipeline_results
    assert outcomes[0].status == "DONE"
    assert len(tap.calls) == 1
    adql, maxrec, dump_to_file = tap.calls[0]
    select, where = adql.lower().split("where")
    assert " ".join(select.split()) == (
        "select source_id, ra, dec, phot_g_mean_mag from gaiadr3.gaia_source"
    )
    assert where.count("contains(") == where.count("circle(") == 1
    assert ("phot_g_mean_mag" in where) == (tap_limit is not None)
    assert maxrec == 200_000 and dump_to_file is False

    (catalog_result,) = result.catalog_results
    provenance = catalog_result["working_catalog_provenance"]
    assert provenance["magnitude_limit"] == tap_limit  # A missing key is not unfiltered.
    assert provenance["fetch_status"] == "SUCCEEDED_COMPLETE"
    assert provenance["coverage_complete"] is True
    assert provenance["margin_arcmin"] == 2.0
    assert provenance["coverage_plan"] == catalog_result["coverage_plan"]
    assert provenance["covering_cone_count"] == 1
    counts = tuple(provenance[k] for k in ("logical_queries", "physical_parts", "provider_attempts"))
    assert counts == (1, 1, 1)
    fetched = n_bright + (tap_limit is None)
    assert provenance["rows_received"] == provenance["unique_sources"] == fetched
    assert provenance["field_promoted_unique_identity_count"] == n_bright
    assert {row["source_id"] for row in storage.sources.values()} == expected_ids

    steps = {step.step_name: step.result for step in outcomes[0].steps}
    selection = steps["select_and_promote_working_gaia_sources"]
    # The faint/unknown-G source really has its own detection and reciprocal match
    # when fetched. Its rejection at promotion isn't due to a missing detection.
    assert selection["matching_diagnostics"]["reciprocal_unique_matches"] == fetched
    assert selection["promoted_new"] == n_bright
    assert steps["detect_sources"]["detected"] == n_bright + 1
    assert steps["match_detections_to_catalog"]["matched"] == n_bright
    assert all(link["details"]["max_sources_per_frame"] == 2000 for link in storage.links)
    forced = steps["run_forced_photometry"]
    counters = tuple(
        forced[f"astrometric_centering_{key}"] for key in ("local_com", "frame_shift", "wcs_fallback")
    )
    supported = n_bright == 20
    assert counters == ((19, 1, 0) if supported else (0, 0, 1))
    assert forced["failed_measurements"] == forced["failed_frames"] == 0
    assert forced["measured"] == forced["inserted_or_updated"] == len(centers) == n_bright
    measurement_inputs = {
        row["flags"]["source_id"]: (xy, row)
        for xy, row in zip(centers, storage.measurements, strict=True)
    }
    assert measurement_inputs.keys() == expected_ids
    assert all(row["flags"]["photometry_estimator"] == "circular_fallback_from_adaptive"
               for row in storage.measurements)
    print(f"synthetic Gaia logical/physical/attempts={counts}, fetched={fetched}, "
          f"promoted={n_bright}, local/frame/wcs counters={counters}")

    def check(source_id, original, true_center, expected, method, reason, local_offset):
        xy, row = measurement_inputs[source_id]
        center = row["flags"]["astrometric_centering"]
        catalog_source_id = row["flags"]["catalog_source_id"]
        link = next(link for link in storage.links if link["catalog_source_id"] == catalog_source_id)
        assert (link["x"], link["y"]) == pytest.approx(original, rel=0, abs=1e-7)
        sky = next(item for item in rows if str(item["source_id"]) == source_id)
        stored_source = storage.sources[catalog_source_id]
        assert (stored_source["ra_deg"], stored_source["dec_deg"]) == (sky["ra"], sky["dec"])
        assert xy == pytest.approx(expected, rel=0, abs=1e-7)
        assert (row["x"], row["y"]) == xy
        offset = (expected[0] - original[0], expected[1] - original[1])
        assert (row["centroid_dx_pix"], row["centroid_dy_pix"]) == pytest.approx(offset, abs=1e-7)
        assert (center["frame_shift_dx_pix"], center["frame_shift_dy_pix"]) == pytest.approx(
            (0.5, -0.25) if supported else (0.0, 0.0), abs=1e-7,
        )
        assert (center["local_com_dx_pix"], center["local_com_dy_pix"]) == pytest.approx(
            local_offset, abs=1e-7,
        )
        assert center["algorithm"] == "gaia_wcs_com_v1"
        assert center["position_method"] == method
        assert center["position_fallback_reason"] == reason
        assert center["neighbor_completeness_proven"] is (tap_limit is None)
        assert center["frame_shift_applied"] is supported
        assert center["frame_shift"]["reason"] == (
            None if supported else "insufficient_current_unsaturated_matches"
        )
        assert center["frame_shift"]["n_current_unsaturated_accepted_matches"] == n_bright
        assert center["frame_shift"]["candidate_pair_evidence_status"] == "complete"
        assert center["frame_shift"]["n_unique_accepted_candidate_pairs"] == n_bright
        assert center["source_detection_run_id"] == _RUN_IDS["SOURCE_DETECTION"]
        assert center["catalog_match_run_id"] == _RUN_IDS["CATALOG_MATCH"]
        assert (center["base_center_x"], center["base_center_y"]) == xy
        assert center["psf_residual_dx_pix"] is center["psf_residual_dy_pix"] is None
        det = storage.detections[center["source_detection_id"]]
        assert (det["x"], det["y"]) == pytest.approx(true_center, rel=0, abs=1e-7)

        def control(x, y):
            return real_measure(
                data, x=x, y=y, aperture_radius_pix=3.0, annulus_inner_pix=8.0,
                annulus_outer_pix=12.0, exptime=10.0, zero_point=0.0, saturation_level_adu=50_000.0,
            ).flux

        expected_flux = control(*expected)
        assert control(*true_center) == pytest.approx(_INJECTED)
        assert row["flux"] == pytest.approx(expected_flux, abs=1e-7)
        assert row["local_background"] == 100.0 and row["flux_err"] > 0
        print(f"synthetic {method}: input=({xy[0]:.6f},{xy[1]:.6f}) "
              f"dx/dy=({row['centroid_dx_pix']:.6f},{row['centroid_dy_pix']:.6f}) "
              f"flux={row['flux']:.6f}, control={expected_flux:.6f}, injected={_INJECTED:.0f}")
        return row, control

    veto_reason = "blend_veto" if tap_limit is None else "neighbor_completeness_unproven"
    crowded, crowded_control = check(
        _CROWDED, (29.375, 30.25), (30.25, 29.75),
        (29.875, 30.0) if supported else (29.375, 30.25),
        "frame_shift" if supported else "wcs", veto_reason, (0.0, 0.0),
    )
    if tap_limit is None:
        neighbor = crowded["flags"]["astrometric_centering"]["local_com_neighbor_diagnostics"]
        assert neighbor["nearest_neighbor_arcsec"] == pytest.approx(4.55, abs=1e-5)
        assert neighbor["blended"] and neighbor["neighbor_margin_sufficient"]
    assert crowded_control(29.375, 30.25) < crowded_control(29.875, 30.0) < _INJECTED
    if supported:
        isolated, isolated_control = check(
            _ISOLATED, (53.375, 30.25), (54.25, 29.75), (54.25, 29.75),
            "local_com", None, (0.375, -0.25),
        )
        neighbors = isolated["flags"]["astrometric_centering"]["local_com_neighbor_diagnostics"]
        assert neighbors["nearest_neighbor_arcsec"] > 10.0 and neighbors["neighbor_margin_sufficient"]
        assert isolated["flux"] == pytest.approx(_INJECTED)
        assert isolated_control(53.375, 30.25) < isolated["flux"]
