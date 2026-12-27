from __future__ import annotations

from types import SimpleNamespace

import pytest

pytest.importorskip("astropy")

from grandgousier.photometry import forced_aperture


def test_active_forced_readers_are_one_frame_bounded(monkeypatch, tmp_path):
    frames = []
    for frame_id in range(1, 5):
        raw_path = tmp_path / f"frame-{frame_id}.fits"
        raw_path.touch()
        frames.append(
            SimpleNamespace(
                frame_id=frame_id,
                raw_path=str(raw_path),
                exptime=10.0,
                airmass=1.0,
                gain=1.0,
                read_noise=2.0,
                instrument_unit=None,
            )
        )

    link_calls: list[tuple[int, ...]] = []
    detection_calls: list[tuple[int, ...]] = []
    link_peaks: list[int] = []
    detection_peaks: list[int] = []

    def read_links(_session, *, frame_ids, catalog_name, limit_per_frame):
        del catalog_name, limit_per_frame
        scope = tuple(int(value) for value in frame_ids)
        link_calls.append(scope)
        assert len(scope) == 1
        frame_id = scope[0]
        links = []
        for offset in range(2):
            source_id = frame_id * 10 + offset
            links.append(
                (
                    forced_aperture.ForcedFrameLink(
                        frame_catalog_link_id=source_id,
                        frame_id=frame_id,
                        catalog_source_id=source_id,
                        x=10.0 + offset,
                        y=11.0 + offset,
                    ),
                    forced_aperture.ForcedCatalogSource(
                        catalog_source_id=source_id,
                        catalog_name="cat",
                        source_id=str(source_id),
                        ra_deg=1.0,
                        dec_deg=2.0,
                        epoch=None,
                        pmra_masyr=None,
                        pmdec_masyr=None,
                        ref_mags={},
                        colors={},
                    ),
                )
            )
        link_peaks.append(len(links))
        return {frame_id: links}

    def read_detections(_session, *, frame_ids, algorithm, detection_run_id):
        del algorithm, detection_run_id
        scope = tuple(int(value) for value in frame_ids)
        detection_calls.append(scope)
        assert len(scope) == 1
        rows = [{"source_detection_id": index} for index in range(100)]
        detection_peaks.append(len(rows))
        return {scope[0]: rows}

    monkeypatch.setattr(forced_aperture, "_select_frames", lambda *_args, **_kwargs: frames)
    monkeypatch.setattr(forced_aperture, "_select_frame_links_bulk", read_links)
    monkeypatch.setattr(forced_aperture, "_load_detection_rows", read_detections)
    monkeypatch.setattr(forced_aperture, "postgres_copy_capable", lambda _session: False)
    monkeypatch.setattr(
        forced_aperture.fits,
        "open",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(OSError("fake FITS failure")),
    )

    result = forced_aperture.run_forced_aperture_photometry(
        object(),
        catalog_name="cat",
        frame_ids=[1, 2, 3, 4],
        instrument_unit_id=1,
        photometry_estimator="adaptive_ellipse",
        adaptive_min_psf_references=6,
        reuse_existing=False,
        dry_run=True,
    )

    assert link_calls == [(1,), (2,), (3,), (4,)]
    assert detection_calls == [(1,), (2,), (3,), (4,)]
    assert max(link_peaks) == 2
    assert max(detection_peaks) == 100
    assert result.prefetched_link_rows == 8
    assert result.selected_links == 8
    assert result.failed_frames == 4
