from __future__ import annotations

from types import SimpleNamespace

import numpy as np
import pytest

pytest.importorskip("astropy")

from grandgousier.photometry import forced_aperture


class _MappingResult:
    def __init__(self, rows):
        self._rows = list(rows)
        self._offset = 0

    def mappings(self):
        return self

    def fetchmany(self, size):
        start = self._offset
        self._offset += int(size)
        return self._rows[start : self._offset]


class _PrefetchSession:
    def __init__(self, result_sets):
        self._result_sets = list(result_sets)
        self.statements = []
        self.commits = 0

    def execute(self, statement):
        self.statements.append(statement)
        rows = self._result_sets.pop(0) if self._result_sets else []
        return _MappingResult(rows)

    def flush(self):
        return None

    def commit(self):
        self.commits += 1


class _FakeHduList:
    def __enter__(self):
        return [SimpleNamespace(data=np.ones((48, 48)), header={})]

    def __exit__(self, *_args):
        return False


def _source(source_id: int) -> forced_aperture.ForcedCatalogSource:
    return forced_aperture.ForcedCatalogSource(
        catalog_source_id=source_id,
        catalog_name="cat",
        source_id=f"source-{source_id}",
        ra_deg=1.0,
        dec_deg=2.0,
        epoch=None,
        pmra_masyr=None,
        pmdec_masyr=None,
        ref_mags={},
        colors={},
    )


def _frame(frame_id: int, tmp_path):
    path = tmp_path / f"frame-{frame_id}.fits"
    path.touch()
    return SimpleNamespace(
        frame_id=frame_id,
        raw_path=str(path),
        exptime=10.0,
        airmass=1.0,
        gain=1.0,
        read_noise=2.0,
        instrument_unit=SimpleNamespace(
            saturation_level_adu=None,
            nominal_gain_e_per_adu=None,
            nominal_read_noise_e=None,
        ),
    )


def _link(frame_id: int, source_id: int) -> forced_aperture.ForcedFrameLink:
    return forced_aperture.ForcedFrameLink(
        frame_catalog_link_id=frame_id * 100 + source_id,
        frame_id=frame_id,
        catalog_source_id=source_id,
        x=20.0,
        y=21.0,
    )


def _run_identity_probe(
    monkeypatch,
    tmp_path,
    *,
    frame_ids: list[int],
    links_by_frame: dict[int, list[tuple[forced_aperture.ForcedFrameLink, forced_aperture.ForcedCatalogSource]]],
    prefetch_rows,
    resolver,
    dry_run: bool = False,
):
    frames = [_frame(frame_id, tmp_path) for frame_id in frame_ids]
    session = _PrefetchSession(prefetch_rows)
    persisted_rows = []

    monkeypatch.setattr(forced_aperture, "_select_frames", lambda *_args, **_kwargs: frames)
    monkeypatch.setattr(
        forced_aperture,
        "_select_frame_links_bulk",
        lambda _session, *, frame_ids, **_kwargs: {
            int(frame_ids[0]): links_by_frame[int(frame_ids[0])]
        },
    )
    monkeypatch.setattr(
        forced_aperture,
        "_get_or_create_calibration_version",
        lambda *_args, **_kwargs: SimpleNamespace(calibration_version_id=91),
    )
    monkeypatch.setattr(
        forced_aperture,
        "_existing_calibration_measurement_count",
        lambda *_args, **_kwargs: 0,
    )
    monkeypatch.setattr(
        forced_aperture,
        "_select_current_gaia_wcs_com_matches",
        lambda *_args, **_kwargs: {},
    )
    monkeypatch.setattr(
        forced_aperture,
        "build_gaia_wcs_com_refinements",
        lambda *_args, **_kwargs: {},
    )
    monkeypatch.setattr(forced_aperture, "postgres_copy_capable", lambda _session: False)
    monkeypatch.setattr(
        forced_aperture.fits,
        "open",
        lambda *_args, **_kwargs: _FakeHduList(),
    )
    monkeypatch.setattr(
        forced_aperture,
        "measure_one_source",
        lambda *_args, **_kwargs: forced_aperture.ApertureMeasurement(
            flux=100.0,
            flux_err=2.0,
            mag_inst=10.0,
            mag_err=0.02,
            local_background=1.0,
            aperture_radius_pix=3.0,
            flags={},
            error_budget={},
        ),
    )
    monkeypatch.setattr(
        forced_aperture,
        "upsert_measurement_rows",
        lambda _session, rows, **_kwargs: persisted_rows.extend(rows) or 1,
    )
    monkeypatch.setattr(forced_aperture, "_get_or_create_object_id", resolver)

    result = forced_aperture.run_forced_aperture_photometry(
        session,
        catalog_name="cat",
        frame_ids=frame_ids,
        instrument_unit_id=1,
        photometry_estimator="circular",
        calibration_name="identity-prefetch-test",
        reuse_existing=False,
        dry_run=dry_run,
    )
    return result, session, persisted_rows


def test_prefetch_existing_links_is_bounded_and_does_not_conflate_ids():
    session = _PrefetchSession(
        [[
            {"catalog_source_id": 17, "object_id": 9017},
            {"catalog_source_id": 18, "object_id": 9018},
        ]]
    )
    cache = {99: 9099}

    assert forced_aperture._prefetch_object_identity_cache(
        session,
        catalog_source_ids=[17, 18, 99, 17],
        object_cache=cache,
    ) == 2
    assert cache == {17: 9017, 18: 9018, 99: 9099}
    assert 9017 not in cache
    assert len(session.statements) == 1
    sql = str(session.statements[0])
    assert "object_catalog_links" in sql
    assert "objects" in sql
    assert "catalog_source_id" in sql
    assert [17, 18] in session.statements[0].compile().params.values()

    # A later frame with only already-resolved IDs does not issue another query.
    assert forced_aperture._prefetch_object_identity_cache(
        session,
        catalog_source_ids=[17, 18],
        object_cache=cache,
    ) == 0
    assert len(session.statements) == 1


def test_prefetch_chunks_a_large_selected_scope():
    rows = [
        {"catalog_source_id": source_id, "object_id": source_id + 100000}
        for source_id in range(1, 514)
    ]
    session = _PrefetchSession([rows[:512], rows[512:]])
    cache = {}

    assert forced_aperture._prefetch_object_identity_cache(
        session,
        catalog_source_ids=range(1, 514),
        object_cache=cache,
    ) == 513
    assert len(session.statements) == 2
    assert all(
        max(len(value) for value in statement.compile().params.values()) <= 512
        for statement in session.statements
    )
    assert cache[1] == 100001
    assert cache[513] == 100513


def test_active_path_prefetches_existing_links_once_and_preserves_measurements(
    monkeypatch, tmp_path
):
    source = _source(17)
    links_by_frame = {
        1: [(_link(1, 17), source)],
        2: [(_link(2, 17), source)],
    }
    resolver_calls = []

    def resolver(_session, selected_source, *, dry_run):
        resolver_calls.append((selected_source.catalog_source_id, dry_run))
        return 9999

    result, session, persisted_rows = _run_identity_probe(
        monkeypatch,
        tmp_path,
        frame_ids=[1, 2],
        links_by_frame=links_by_frame,
        prefetch_rows=[[{"catalog_source_id": 17, "object_id": 7017}]],
        resolver=resolver,
    )

    assert resolver_calls == []
    assert len(session.statements) == 1
    assert result.object_identity_cache_misses == 0
    assert result.object_identity_cache_hits == 2
    assert [row["object_id"] for row in persisted_rows] == [7017, 7017]
    assert [row["flux"] for row in persisted_rows] == [100.0, 100.0]


@pytest.mark.parametrize("resolution_kind", ["missing", "ambiguous"])
def test_prefetch_miss_keeps_canonical_creation_path(
    monkeypatch, tmp_path, resolution_kind
):
    source = _source(23 if resolution_kind == "missing" else 24)
    link = _link(1, source.catalog_source_id)
    resolver_calls = []

    def resolver(_session, selected_source, *, dry_run):
        resolver_calls.append((selected_source.catalog_source_id, dry_run))
        # The canonical resolver creates a fresh identity when the source is
        # absent or its nearby candidates are ambiguous.
        return 8023 if resolution_kind == "missing" else 8024

    result, session, persisted_rows = _run_identity_probe(
        monkeypatch,
        tmp_path,
        frame_ids=[1, 2],
        links_by_frame={
            1: [(link, source)],
            2: [(_link(2, source.catalog_source_id), source)],
        },
        prefetch_rows=[[]],
        resolver=resolver,
    )

    assert resolver_calls == [(source.catalog_source_id, False)]
    assert len(session.statements) == 1
    assert result.object_identity_cache_misses == 1
    assert result.object_identity_cache_hits == 1
    assert len(persisted_rows) == 2
    assert [row["object_id"] for row in persisted_rows] == [
        8023 if resolution_kind == "missing" else 8024,
        8023 if resolution_kind == "missing" else 8024,
    ]


def test_invalid_existing_link_stays_out_of_cache_and_reaches_resolver(
    monkeypatch, tmp_path
):
    source = _source(31)
    resolver_calls = []

    def resolver(_session, selected_source, *, dry_run):
        resolver_calls.append((selected_source.catalog_source_id, dry_run))
        raise RuntimeError(
            "object_catalog_links points to missing object: catalog_source_id=31"
        )

    result, session, persisted_rows = _run_identity_probe(
        monkeypatch,
        tmp_path,
        frame_ids=[1],
        links_by_frame={1: [(_link(1, 31), source)]},
        # The Object join in the prefetch excludes a dangling target.
        prefetch_rows=[[]],
        resolver=resolver,
    )

    assert resolver_calls == [(31, False)]
    assert len(session.statements) == 1
    assert persisted_rows == []
    assert result.failed_measurements == 1
    assert result.failure_samples[0]["stage"] == "object_identity"


def test_dry_run_prefetches_existing_links_but_never_creates_missing_identity(
    monkeypatch, tmp_path
):
    source = _source(41)
    resolver_calls = []

    def resolver(_session, selected_source, *, dry_run):
        resolver_calls.append((selected_source.catalog_source_id, dry_run))
        return None

    result, session, persisted_rows = _run_identity_probe(
        monkeypatch,
        tmp_path,
        frame_ids=[1],
        links_by_frame={1: [(_link(1, 41), source)]},
        prefetch_rows=[[]],
        resolver=resolver,
        dry_run=True,
    )

    assert resolver_calls == [(41, True)]
    assert len(session.statements) == 1
    assert session.commits == 0
    assert persisted_rows == []
    assert result.inserted_or_updated == 0
