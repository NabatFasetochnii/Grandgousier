from __future__ import annotations

import pytest

pytest.importorskip("astropy")

from grandgousier.photometry.forced_aperture import (
    FORCED_FRAME_LINK_FETCH_BATCH_SIZE,
    _select_frame_links_bounded,
)
from grandgousier.quality.psf_field import (
    PSF_DETECTION_FETCH_BATCH_SIZE,
    PSF_IDENTITY_FETCH_BATCH_SIZE,
    _load_detection_identities_for_frame,
    _load_detection_rows_for_frame,
)


class _ChunkedMappings:
    def __init__(self, rows):
        self.rows = list(rows)
        self.offset = 0
        self.requested: list[int] = []

    def mappings(self):
        return self

    def fetchmany(self, size):
        size = int(size)
        self.requested.append(size)
        start = self.offset
        self.offset += size
        return self.rows[start : self.offset]


class _ChunkedSession:
    def __init__(self, results):
        self.results = list(results)
        self.execute_calls = 0

    def execute(self, _statement):
        result = self.results[self.execute_calls]
        self.execute_calls += 1
        return result


def _source_row(source_id: int) -> dict:
    return {
        "catalog_source_id": source_id,
        "catalog_name": "cat",
        "source_id": f"source-{source_id}",
        "ra_deg": 1.0,
        "dec_deg": 2.0,
        "epoch": None,
        "pmra_masyr": None,
        "pmdec_masyr": None,
        "ref_mags": {},
        "colors": {},
    }


def test_forced_frame_link_reader_fetches_one_frame_in_bounded_batches():
    link_rows = [
        {
            "frame_catalog_link_id": index,
            "frame_id": 9,
            "catalog_source_id": index,
            "x": float(index),
            "y": float(index),
        }
        for index in range(FORCED_FRAME_LINK_FETCH_BATCH_SIZE + 1)
    ]
    source_rows = [_source_row(index) for index in range(len(link_rows))]
    link_result = _ChunkedMappings(link_rows)
    source_result = _ChunkedMappings(source_rows)
    session = _ChunkedSession([link_result, source_result])

    links = _select_frame_links_bounded(
        session,
        frame_id=9,
        catalog_name="cat",
        limit_per_frame=None,
    )

    assert len(links) == len(link_rows)
    assert [item[0].frame_catalog_link_id for item in links[:2]] == [0, 1]
    assert links[-1][1].source_id == f"source-{len(link_rows) - 1}"
    assert session.execute_calls == 2
    assert max(link_result.requested) == FORCED_FRAME_LINK_FETCH_BATCH_SIZE
    assert max(source_result.requested) == FORCED_FRAME_LINK_FETCH_BATCH_SIZE


def test_psf_detection_and_identity_readers_preserve_order_and_nearest_identity():
    detection_rows = [
        {
            "source_detection_id": 1,
            "frame_id": 4,
            "x": 10.0,
            "y": 11.0,
            "peak_adu": 100.0,
            "snr": 30.0,
            "local_background": 2.0,
            "flags": {},
        },
        {
            "source_detection_id": 2,
            "frame_id": 4,
            "x": 12.0,
            "y": 13.0,
            "peak_adu": 90.0,
            "snr": 20.0,
            "local_background": 2.0,
            "flags": {},
        },
    ]
    identity_rows = [
        {
            "source_detection_id": 1,
            "catalog_source_id": 101,
            "catalog_name": "cat",
            "source_id": "nearest",
            "sep_arcsec": 0.2,
            "detection_catalog_match_id": 1,
        },
        {
            "source_detection_id": 1,
            "catalog_source_id": 102,
            "catalog_name": "cat",
            "source_id": "farther",
            "sep_arcsec": 0.8,
            "detection_catalog_match_id": 2,
        },
        {
            "source_detection_id": 2,
            "catalog_source_id": 103,
            "catalog_name": "cat",
            "source_id": "second",
            "sep_arcsec": 0.4,
            "detection_catalog_match_id": 3,
        },
    ]
    detection_result = _ChunkedMappings(detection_rows)
    identity_result = _ChunkedMappings(identity_rows)
    detection_session = _ChunkedSession([detection_result])
    identity_session = _ChunkedSession([identity_result])

    rows = _load_detection_rows_for_frame(
        detection_session,
        frame_id=4,
        algorithm="numpy_localmax_v1",
    )
    identities = _load_detection_identities_for_frame(identity_session, frame_id=4)

    assert [row["source_detection_id"] for row in rows] == [1, 2]
    assert identities[1]["source_id"] == "nearest"
    assert identities[2]["source_id"] == "second"
    assert max(detection_result.requested) == PSF_DETECTION_FETCH_BATCH_SIZE
    assert max(identity_result.requested) == PSF_IDENTITY_FETCH_BATCH_SIZE
