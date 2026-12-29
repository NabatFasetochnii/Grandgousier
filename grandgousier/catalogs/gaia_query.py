from __future__ import annotations

import asyncio
import csv
import gzip
import http.client
import inspect
import io
import json
import math
import re
import time
import warnings
import xml.etree.ElementTree as ET
import zlib
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Self
from urllib.parse import urljoin, urlsplit

import numpy as np
import requests
from astropy import units as u
from astropy.coordinates import SkyCoord
from astropy.io import fits
from astropy.wcs import WCS, FITSFixedWarning
from sqlalchemy import case, func, literal, or_, select
from sqlalchemy.dialects.postgresql import JSONB, insert
from sqlalchemy.orm import Session, selectinload
from tqdm import tqdm

from grandgousier.catalogs.frame_match import match_catalog_to_frames
from grandgousier.catalogs.gaia_uws import (
    MAX_DIAGNOSTIC_BYTES,
    TERMINAL_ERROR_PHASES,
    TapJobError,
    parse_error_document,
    parse_job_description,
    safe_server_message,
)
from grandgousier.catalogs.import_catalog import make_catalog_source_uid
from grandgousier.db.models import CatalogSource, Frame, ObjectCatalogLink

GAIA_DR3_RELEASE = "DR3"
GAIA_DR3_TABLE = "gaiadr3.gaia_source"
GAIA_WORKING_CATALOG_COLUMNS = ("source_id", "ra", "dec", "phot_g_mean_mag")
GAIA_WORKING_CATALOG_DEFAULT_MAXREC = 200_000
# Automatic archive acquisition is bounded at G<=20.  The low-level fetch API
# intentionally keeps ``mag_limit=None`` as its explicit unbounded mode.
GAIA_AUTOMATIC_CATALOG_DEFAULT_MAG_LIMIT = 20.0

_GAIA_MAX_COVER_GROUPS = 8
# Margin for spherical arithmetic on binary64 angles (0.36 microarcsec).
_GAIA_ANGLE_GUARD_DEG = 1e-10
_GaiaCone = tuple[float, float, float]
_GaiaDecBand = tuple[float | None, float | None]


@dataclass
class GaiaQueryResult:
    selected_frames: int = 0
    queried_frames: int = 0
    queried_cones: int = 0
    row_limit_reached_cones: int = 0
    read_rows: int = 0
    inserted_or_updated: int = 0
    linked: int = 0
    skipped_missing_file: int = 0
    failed_frames: int = 0
    skipped_oversized_cones: int = 0
    failed_footprint_reasons: dict[str, int] = field(default_factory=dict)
    sample_failed_footprints: list[dict[str, Any]] = field(default_factory=list)
    query_provider: str | None = None
    query_provider_failures: dict[str, str] = field(default_factory=dict)
    dry_run: bool = False
    catalog_name: str = "gaia_dr3"
    query_mode: str = "per_frame"
    effective_query_mode: str | None = None


@dataclass(frozen=True)
class _GaiaTapProvider:
    name: str
    client: Any
    table_name: str = GAIA_DR3_TABLE


class _StaticTapJob:
    """Minimal TAP-job compatibility wrapper for a materialized TAP response."""

    def __init__(self, response: _TapResponse):
        self.response = response

    def get_results(self) -> list[_TapCsvRow]:
        if not self.response.complete:
            status = self.response.query_status or "unknown status"
            raise _TapIncompleteResponseError(
                f"TAP {self.response.format} response is incomplete ({status})",
                query_status=self.response.query_status,
            )
        return self.response.rows


class _TapCsvRow(dict):
    """Mapping row with the ``colnames`` attribute expected by Astropy rows."""

    @property
    def colnames(self) -> list[str]:
        return list(self.keys())


class GaiaWorkingCatalog:
    """Compact, in-memory Gaia identity/position snapshot with explicit lifecycle.

    Source identifiers are fixed-width NumPy Unicode text (never floating point or
    platform-sized integers); the three numeric columns are contiguous float64
    arrays.  This object deliberately has no dataclass/payload serializer.
    """

    __slots__ = (
        "_closed",
        "_dec_deg",
        "_g_mag",
        "_nearest_neighbor_cache",
        "_nearest_neighbor_catalog",
        "_online_field_coverage",
        "_ra_deg",
        "_source_id_to_index",
        "_source_ids",
        "_spatial_index",
    )

    def __init__(self, rows: Iterable[Any] = ()) -> None:
        self._closed = False
        self._spatial_index = None
        unique: dict[str, tuple[float, float, float]] = {}
        table_columns = _working_catalog_table_columns(rows)
        if table_columns is None:
            for row in rows:
                source_id, ra, dec, g_mag = _normalise_working_catalog_row(row)
                candidate = (ra, dec, g_mag)
                previous = unique.get(source_id)
                if previous is None or _working_row_order(candidate) < _working_row_order(previous):
                    unique[source_id] = candidate
        else:
            _merge_working_catalog_table_rows(unique, table_columns)
        self._set_arrays(unique)

    @classmethod
    def _from_unique_rows(
        cls, rows: Mapping[str, tuple[float, float, float]]
    ) -> GaiaWorkingCatalog:
        catalog = cls.__new__(cls)
        catalog._closed = False
        catalog._spatial_index = None
        catalog._set_arrays(rows)
        return catalog

    def _set_arrays(self, rows: Mapping[str, tuple[float, float, float]]) -> None:
        self._spatial_index = None
        self._nearest_neighbor_catalog = None
        self._nearest_neighbor_cache: dict[int, float | None] = {}
        self._online_field_coverage: tuple[frozenset[int], str] | None = None
        source_ids = sorted(rows, key=lambda source_id: (int(source_id), source_id))
        width = max((len(source_id) for source_id in source_ids), default=1)
        self._source_ids = np.asarray(source_ids, dtype=f"<U{width}")
        self._source_id_to_index = {
            str(source_id): index for index, source_id in enumerate(source_ids)
        }
        self._ra_deg = np.asarray([rows[source_id][0] for source_id in source_ids], dtype=np.float64)
        self._dec_deg = np.asarray([rows[source_id][1] for source_id in source_ids], dtype=np.float64)
        self._g_mag = np.asarray([rows[source_id][2] for source_id in source_ids], dtype=np.float64)
        for array in (self._source_ids, self._ra_deg, self._dec_deg, self._g_mag):
            array.flags.writeable = False

    def _ensure_open(self) -> None:
        if self._closed:
            raise RuntimeError("Gaia working catalog is closed")

    @staticmethod
    def _readonly_view(array: np.ndarray) -> np.ndarray:
        view = array.view()
        view.flags.writeable = False
        return view

    @property
    def source_ids(self) -> np.ndarray:
        self._ensure_open()
        return self._readonly_view(self._source_ids)

    @property
    def ra_deg(self) -> np.ndarray:
        self._ensure_open()
        return self._readonly_view(self._ra_deg)

    @property
    def dec_deg(self) -> np.ndarray:
        self._ensure_open()
        return self._readonly_view(self._dec_deg)

    @property
    def g_mag(self) -> np.ndarray:
        self._ensure_open()
        return self._readonly_view(self._g_mag)

    def __len__(self) -> int:
        self._ensure_open()
        return len(self._source_ids)

    def _bind_online_field_coverage(
        self, frame_ids: Iterable[int], provenance: dict[str, Any]
    ) -> None:
        """Keep proof tied to this live snapshot, not to a reconstructed subset."""
        self._ensure_open()
        self._online_field_coverage = (
            frozenset(frame_ids), json.dumps(provenance, sort_keys=True, allow_nan=False)
        )

    def _covers_online_frames(
        self, frame_ids: Iterable[int], provenance: dict[str, Any]
    ) -> bool:
        if self._online_field_coverage is None:
            return False
        covered_frames, fetch_provenance = self._online_field_coverage
        selected_frames = frozenset(frame_ids)
        return (
            bool(selected_frames)
            and selected_frames.issubset(covered_frames)
            and fetch_provenance == json.dumps(provenance, sort_keys=True, allow_nan=False)
        )

    def clear(self) -> None:
        """Release all rows while leaving this catalog open and reusable as empty."""

        self._ensure_open()
        self._set_arrays({})

    def close(self) -> None:
        """Release owned arrays and permanently disable access to this catalog."""

        if not self._closed:
            self._set_arrays({})
            self._closed = True

    def __enter__(self) -> Self:
        self._ensure_open()
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        self.close()

    def match_nearest(
        self,
        ra_deg: Any,
        dec_deg: Any,
        *,
        radius_arcsec: float,
        max_positions: int = 100_000,
        max_pair_comparisons: int = 100_000_000,
    ) -> tuple[np.ndarray, np.ndarray]:
        """Return nearest catalog indices and separations, bounded by radius/work.

        Unmatched positions have index ``-1`` and infinite separation.  The
        spherical neighbor grid handles RA wrap and polar coordinates without
        allocating an all-pairs matrix.  ``max_pair_comparisons`` caps exact
        candidate distance evaluations; ties resolve to the first
        (source-ID-sorted) row.
        """

        self._ensure_open()
        try:
            radius = float(radius_arcsec)
        except (TypeError, ValueError):
            raise ValueError("radius_arcsec must be a finite positive number") from None
        if not math.isfinite(radius) or radius <= 0 or radius > 180.0 * 3600.0:
            raise ValueError("radius_arcsec must be a finite positive number")
        if isinstance(max_positions, bool) or not isinstance(max_positions, (int, np.integer)):
            raise TypeError("max_positions must be a positive integer")
        if max_positions <= 0:
            raise ValueError("max_positions must be a positive integer")
        if (
            isinstance(max_pair_comparisons, bool)
            or not isinstance(max_pair_comparisons, (int, np.integer))
        ):
            raise TypeError("max_pair_comparisons must be a positive integer")
        if max_pair_comparisons <= 0:
            raise ValueError("max_pair_comparisons must be a positive integer")

        try:
            query_ra = np.asarray(ra_deg, dtype=np.float64)
            query_dec = np.asarray(dec_deg, dtype=np.float64)
        except (TypeError, ValueError):
            raise ValueError("input coordinates must be numeric one-dimensional arrays") from None
        if query_ra.ndim != 1 or query_dec.ndim != 1 or query_ra.shape != query_dec.shape:
            raise ValueError("input RA/Dec must be same-length one-dimensional arrays")
        if len(query_ra) > max_positions:
            raise ValueError("input position count exceeds max_positions")
        if not np.all(np.isfinite(query_ra)) or not np.all(np.isfinite(query_dec)):
            raise ValueError("input coordinates must be finite")
        if np.any((query_dec < -90.0) | (query_dec > 90.0)):
            raise ValueError("input declinations must be within [-90, 90] degrees")

        indices = np.full(len(query_ra), -1, dtype=np.int64)
        separations = np.full(len(query_ra), np.inf, dtype=np.float64)
        if not len(query_ra) or not len(self._source_ids):
            return indices, separations
        max_chord = 2.0 * math.sin(math.radians(radius / 3600.0) / 2.0)
        search_chord = max_chord + 1e-15
        spatial_index = self._spatial_index
        if spatial_index is None or spatial_index[0] != search_chord:
            source_vectors = _unit_sky_vectors(self._ra_deg, self._dec_deg)
            source_cells = np.floor((source_vectors + 1.0) / search_chord).astype(np.int64)
            buckets: dict[tuple[int, int, int], list[int]] = {}
            for source_index, cell in enumerate(source_cells):
                key = (int(cell[0]), int(cell[1]), int(cell[2]))
                buckets.setdefault(key, []).append(source_index)
            spatial_index = (search_chord, buckets)
            self._spatial_index = spatial_index

        buckets = spatial_index[1]
        arcsec_per_radian = 180.0 * 3600.0 / math.pi
        tie_rtol = 32.0 * np.finfo(np.float64).eps
        candidate_evaluations = 0
        for query_index, (query_ra_value, query_dec_value) in enumerate(zip(query_ra, query_dec)):
            query_ra_rad = math.radians(float(np.remainder(query_ra_value, 360.0)))
            query_dec_rad = math.radians(float(query_dec_value))
            query_cos_dec_for_vector = math.cos(query_dec_rad)
            query_vector = np.asarray(
                (
                    query_cos_dec_for_vector * math.cos(query_ra_rad),
                    query_cos_dec_for_vector * math.sin(query_ra_rad),
                    math.sin(query_dec_rad),
                ),
                dtype=np.float64,
            )
            lower = (
                np.floor((query_vector - search_chord + 1.0) / search_chord).astype(np.int64) - 1
            )
            upper = (
                np.floor((query_vector + search_chord + 1.0) / search_chord).astype(np.int64) + 1
            )
            candidates: list[int] = []
            remaining_work = max_pair_comparisons - candidate_evaluations
            for x_cell in range(int(lower[0]), int(upper[0]) + 1):
                for y_cell in range(int(lower[1]), int(upper[1]) + 1):
                    for z_cell in range(int(lower[2]), int(upper[2]) + 1):
                        bucket = buckets.get((x_cell, y_cell, z_cell), ())
                        if len(candidates) + len(bucket) > remaining_work:
                            raise ValueError("nearest-match work exceeds max_pair_comparisons")
                        candidates.extend(bucket)
            if not candidates:
                continue
            candidate_evaluations += len(candidates)

            candidate_indices = np.sort(np.asarray(candidates, dtype=np.int64))
            query_ra_normalized = float(np.remainder(query_ra_value, 360.0))
            delta_ra_deg = np.remainder(
                self._ra_deg[candidate_indices] - query_ra_normalized + 180.0, 360.0
            ) - 180.0
            catalog_dec_rad = np.deg2rad(self._dec_deg[candidate_indices])
            delta_dec_half = (catalog_dec_rad - query_dec_rad) / 2.0
            delta_ra_half = np.deg2rad(delta_ra_deg) / 2.0
            query_cos_dec = 0.0 if abs(float(query_dec_value)) == 90.0 else math.cos(query_dec_rad)
            catalog_cos_dec = np.cos(catalog_dec_rad)
            catalog_cos_dec[np.abs(self._dec_deg[candidate_indices]) == 90.0] = 0.0
            haversine = np.sin(delta_dec_half) ** 2 + (
                query_cos_dec * catalog_cos_dec * np.sin(delta_ra_half) ** 2
            )
            np.clip(haversine, 0.0, 1.0, out=haversine)

            best_haversine = float(np.min(haversine))
            tied = np.flatnonzero(
                np.isclose(haversine, best_haversine, rtol=tie_rtol, atol=0.0)
            )
            best_local = int(tied[0])
            best_chord = 2.0 * math.sqrt(float(haversine[best_local]))
            if best_chord <= search_chord:
                indices[query_index] = candidate_indices[best_local]
                angle = 2.0 * math.atan2(
                    math.sqrt(float(haversine[best_local])),
                    math.sqrt(max(0.0, 1.0 - float(haversine[best_local]))),
                )
                separations[query_index] = angle * arcsec_per_radian
        return indices, separations

    def match_detections(
        self,
        detection_ids: Sequence[int],
        ra_deg: Any,
        dec_deg: Any,
        *,
        radius_arcsec: float,
        max_positions: int = 100_000,
        max_pair_comparisons: int = 100_000_000,
    ) -> list[tuple[int, str, float]]:
        """Return the legacy deterministic nearest assignment for diagnostics only.

        Promotion authority uses :meth:`select_unique_detection_matches` instead:
        greedy nearest assignment is useful to inspect, but must not resolve a
        candidate graph with ambiguity or source competition.
        """

        normalized_detection_ids, candidates = self._detection_candidate_edges(
            detection_ids,
            ra_deg,
            dec_deg,
            radius_arcsec=radius_arcsec,
            max_positions=max_positions,
            max_pair_comparisons=max_pair_comparisons,
        )
        used_detections: set[int] = set()
        used_sources: set[int] = set()
        accepted: list[tuple[int, str, float]] = []
        for separation, query_index, source_index in candidates:
            detection_id = normalized_detection_ids[query_index]
            if detection_id in used_detections or source_index in used_sources:
                continue
            used_detections.add(detection_id)
            used_sources.add(source_index)
            accepted.append(
                (detection_id, str(self._source_ids[source_index]), float(separation))
            )
        return accepted

    def select_unique_detection_matches(
        self,
        detection_ids: Sequence[int],
        ra_deg: Any,
        dec_deg: Any,
        *,
        radius_arcsec: float,
        max_positions: int = 100_000,
        max_pair_comparisons: int = 100_000_000,
    ) -> tuple[list[tuple[int, str, float]], dict[str, int]]:
        """Select only reciprocal degree-one pairs from this frame's radius graph.

        ``reciprocal_unique_matches`` counts pairs whose detection and Gaia candidate
        degrees are both one. ``ambiguous_detections`` counts detections with multiple
        Gaia candidates, while ``conflicting_gaia_sources`` counts Gaia sources that
        candidate-match multiple detections. Ambiguities are never resolved by distance
        or stable ordering. The diagnostics contain bounded counts only.
        """

        normalized_detection_ids, candidates = self._detection_candidate_edges(
            detection_ids,
            ra_deg,
            dec_deg,
            radius_arcsec=radius_arcsec,
            max_positions=max_positions,
            max_pair_comparisons=max_pair_comparisons,
        )
        detection_candidate_counts = [0] * len(normalized_detection_ids)
        source_candidate_counts: dict[int, int] = {}
        for _separation, detection_index, source_index in candidates:
            detection_candidate_counts[detection_index] += 1
            source_candidate_counts[source_index] = (
                source_candidate_counts.get(source_index, 0) + 1
            )

        selected_candidates = [
            (separation, detection_index, source_index)
            for separation, detection_index, source_index in candidates
            if detection_candidate_counts[detection_index] == 1
            and source_candidate_counts[source_index] == 1
        ]
        selected_candidates.sort(key=lambda candidate: (candidate[1], candidate[2]))
        matches = [
            (
                normalized_detection_ids[detection_index],
                str(self._source_ids[source_index]),
                float(separation),
            )
            for separation, detection_index, source_index in selected_candidates
        ]
        diagnostics = {
            "detections_considered": len(normalized_detection_ids),
            "reciprocal_unique_matches": len(matches),
            "ambiguous_detections": sum(
                count > 1 for count in detection_candidate_counts
            ),
            "conflicting_gaia_sources": sum(
                count > 1 for count in source_candidate_counts.values()
            ),
        }
        return matches, diagnostics

    def _detection_candidate_edges(
        self,
        detection_ids: Sequence[int],
        ra_deg: Any,
        dec_deg: Any,
        *,
        radius_arcsec: float,
        max_positions: int,
        max_pair_comparisons: int,
    ) -> tuple[list[int], list[tuple[float, int, int]]]:
        """Build the bounded in-radius candidate graph for one frame."""

        self._ensure_open()
        try:
            radius = float(radius_arcsec)
        except (TypeError, ValueError):
            raise ValueError("radius_arcsec must be a finite positive number") from None
        if not math.isfinite(radius) or radius <= 0 or radius > 180.0 * 3600.0:
            raise ValueError("radius_arcsec must be a finite positive number")
        if isinstance(max_positions, bool) or not isinstance(max_positions, (int, np.integer)):
            raise TypeError("max_positions must be a positive integer")
        if max_positions <= 0:
            raise ValueError("max_positions must be a positive integer")
        if (
            isinstance(max_pair_comparisons, bool)
            or not isinstance(max_pair_comparisons, (int, np.integer))
        ):
            raise TypeError("max_pair_comparisons must be a positive integer")
        if max_pair_comparisons <= 0:
            raise ValueError("max_pair_comparisons must be a positive integer")

        try:
            query_ra = np.asarray(ra_deg, dtype=np.float64)
            query_dec = np.asarray(dec_deg, dtype=np.float64)
        except (TypeError, ValueError):
            raise ValueError("input coordinates must be numeric one-dimensional arrays") from None
        if query_ra.ndim != 1 or query_dec.ndim != 1 or query_ra.shape != query_dec.shape:
            raise ValueError("input RA/Dec must be same-length one-dimensional arrays")
        if len(query_ra) > max_positions:
            raise ValueError("input position count exceeds max_positions")
        if len(detection_ids) != len(query_ra):
            raise ValueError("detection IDs and input coordinates must have equal lengths")
        if not np.all(np.isfinite(query_ra)) or not np.all(np.isfinite(query_dec)):
            raise ValueError("input coordinates must be finite")
        if np.any((query_dec < -90.0) | (query_dec > 90.0)):
            raise ValueError("input declinations must be within [-90, 90] degrees")

        normalized_detection_ids: list[int] = []
        for detection_id in detection_ids:
            if isinstance(detection_id, bool) or not isinstance(detection_id, (int, np.integer)):
                raise TypeError("detection IDs must be integers")
            normalized_detection_ids.append(int(detection_id))
        if len(set(normalized_detection_ids)) != len(normalized_detection_ids):
            raise ValueError("detection IDs must be unique within the frame")
        if not len(query_ra) or not len(self._source_ids):
            return normalized_detection_ids, []

        max_chord = 2.0 * math.sin(math.radians(radius / 3600.0) / 2.0)
        search_chord = max_chord + 1e-15
        spatial_index = self._spatial_index
        if spatial_index is None or spatial_index[0] != search_chord:
            source_vectors = _unit_sky_vectors(self._ra_deg, self._dec_deg)
            source_cells = np.floor((source_vectors + 1.0) / search_chord).astype(np.int64)
            buckets: dict[tuple[int, int, int], list[int]] = {}
            for source_index, cell in enumerate(source_cells):
                key = (int(cell[0]), int(cell[1]), int(cell[2]))
                buckets.setdefault(key, []).append(source_index)
            spatial_index = (search_chord, buckets)
            self._spatial_index = spatial_index

        buckets = spatial_index[1]
        candidate_evaluations = 0
        candidates: list[tuple[float, int, int]] = []
        for query_index, (query_ra_value, query_dec_value) in enumerate(zip(query_ra, query_dec)):
            query_ra_rad = math.radians(float(np.remainder(query_ra_value, 360.0)))
            query_dec_rad = math.radians(float(query_dec_value))
            query_cos_dec = math.cos(query_dec_rad)
            query_vector = np.asarray(
                (
                    query_cos_dec * math.cos(query_ra_rad),
                    query_cos_dec * math.sin(query_ra_rad),
                    math.sin(query_dec_rad),
                ),
                dtype=np.float64,
            )
            lower = (
                np.floor((query_vector - search_chord + 1.0) / search_chord).astype(np.int64) - 1
            )
            upper = (
                np.floor((query_vector + search_chord + 1.0) / search_chord).astype(np.int64) + 1
            )
            source_candidates: list[int] = []
            remaining_work = max_pair_comparisons - candidate_evaluations
            for x_cell in range(int(lower[0]), int(upper[0]) + 1):
                for y_cell in range(int(lower[1]), int(upper[1]) + 1):
                    for z_cell in range(int(lower[2]), int(upper[2]) + 1):
                        bucket = buckets.get((x_cell, y_cell, z_cell), ())
                        if len(source_candidates) + len(bucket) > remaining_work:
                            raise ValueError("detection-match work exceeds max_pair_comparisons")
                        source_candidates.extend(bucket)
            if not source_candidates:
                continue
            candidate_evaluations += len(source_candidates)

            # Sorting the grid hits restores the catalog's stable source-ID order.
            for source_index in sorted(source_candidates):
                separation = _working_sky_sep_arcsec(
                    float(query_ra_value),
                    float(query_dec_value),
                    float(self._ra_deg[source_index]),
                    float(self._dec_deg[source_index]),
                )
                if separation <= radius:
                    candidates.append((separation, query_index, source_index))

        # Keep diagnostic nearest assignment ties stable without letting this
        # ordering influence reciprocal-unique promotion selection.
        candidates.sort(key=lambda candidate: (candidate[0], candidate[1], candidate[2]))
        return normalized_detection_ids, candidates

    def nearest_neighbor_separations(
        self, source_ids: Iterable[str]
    ) -> dict[str, float | None]:
        """Return each requested source's nearest *other* row separation in arcsec.

        This operates only on the in-memory catalog. Callers must separately prove
        that the catalog is complete for the requested footprint before treating a
        missing/large separation as evidence of isolation.
        """

        self._ensure_open()
        requested = list(dict.fromkeys(str(source_id) for source_id in source_ids))
        output: dict[str, float | None] = {source_id: None for source_id in requested}
        valid = [
            (source_id, self._source_id_to_index[source_id])
            for source_id in requested
            if source_id in self._source_id_to_index
        ]
        if len(self._source_ids) < 2 or not valid:
            return output

        if self._nearest_neighbor_catalog is None:
            self._nearest_neighbor_catalog = SkyCoord(
                ra=self._ra_deg * u.deg,
                dec=self._dec_deg * u.deg,
                frame="icrs",
            )
        uncached = [
            (source_id, index)
            for source_id, index in valid
            if index not in self._nearest_neighbor_cache
        ]
        if uncached:
            target_indices = np.asarray(
                [index for _source_id, index in uncached], dtype=np.int64
            )
            target_coordinates = SkyCoord(
                ra=self._ra_deg[target_indices] * u.deg,
                dec=self._dec_deg[target_indices] * u.deg,
                frame="icrs",
            )
            _nearest_indices, separations, _ = target_coordinates.match_to_catalog_sky(
                self._nearest_neighbor_catalog,
                nthneighbor=2,
            )
            for (_source_id, index), separation in zip(
                uncached, separations.arcsec, strict=True
            ):
                value = float(separation)
                self._nearest_neighbor_cache[index] = (
                    value if math.isfinite(value) else None
                )
        for source_id, index in valid:
            output[source_id] = self._nearest_neighbor_cache[index]
        return output


@dataclass(frozen=True)
class _TapResponse:
    rows: list[_TapCsvRow]
    format: str
    complete: bool
    query_status: str | None = None


class _TapIncompleteResponseError(RuntimeError):
    """Raised instead of exposing partial rows as a successful TAP result."""

    def __init__(self, message: str, *, query_status: str | None = None):
        self.query_status = query_status
        super().__init__(message)


class _TapQueryStatusError(RuntimeError):
    """A TAP protocol error with only its bounded, sanitized INFO detail."""


class _AstroqueryBoundedConnectionHandler:
    """Per-client connection factory with connect/read and job budgets.

    Astroquery's documented ``TapPlus`` constructor accepts a per-client
    connection handler, but its stock handler creates ``http.client`` sockets
    without a timeout.  This small handler keeps astroquery's TAP/UWS machinery
    and only supplies bounded sockets; it does not alter process-wide socket or
    SSL state.
    """

    def __init__(self, host: str, port: int, sslport: int, timeout_sec: float):
        self.host = host
        self.port = int(port)
        self.sslport = int(sslport)
        self.timeout_sec = float(timeout_sec)
        self.deadline: float | None = None

    def begin_request_budget(self) -> None:
        self.deadline = time.monotonic() + self.timeout_sec

    def _remaining_timeout(self) -> float:
        if self.deadline is None:
            return self.timeout_sec
        remaining = self.deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Gaia TAP request budget exhausted")
        return min(self.timeout_sec, remaining)

    def get_connection(
        self, *, ishttps: bool = False, cookie: Any = None, verbose: bool = False
    ):
        if ishttps or cookie is not None:
            return self.get_connection_secure(verbose)
        return http.client.HTTPConnection(self.host, self.port, timeout=self._remaining_timeout())

    def get_connection_secure(self, verbose: bool = False):
        return http.client.HTTPSConnection(
            self.host,
            self.sslport,
            timeout=self._remaining_timeout(),
        )


class _HttpCsvTapClient:
    """Small synchronous TAP client that requests CSV and safely accepts VOTable.

    ``astroquery.utils.tap.Tap`` currently exposes two platform/service
    interoperability problems relevant to the clean rebuild: Gaia@AIP can reject
    its default Accept header with HTTP 406, while the ARI VOTable/BINARY parser
    can overflow on Windows when a 64-bit Gaia ``source_id`` is decoded through a
    C ``long``.  The TAP protocol itself is fine.  Requesting CSV over the standard
    ``/sync`` endpoint avoids both client-side failure modes. Some services still
    answer with VOTable XML, so response parsing is selected from the body and
    Content-Type; Gaia ``source_id`` remains an exact decimal string in either format.
    """

    def __init__(self, base_url: str, *, timeout_sec: float | None = 120.0):
        self.base_url = base_url.rstrip("/")
        self.sync_url = f"{self.base_url}/sync"
        self.timeout = None if timeout_sec is None else float(timeout_sec)

    def launch_job(self, query: str, maxrec: int | None = None):
        response = _tap_sync_response(
            self.sync_url,
            query=query,
            max_rows=maxrec,
            timeout_sec=self.timeout,
        )
        return _StaticTapJob(response)


class _HttpAsyncTapClient:
    """Small UWS/TAP async transport that keeps QUERY_STATUS in memory."""

    def __init__(
        self,
        base_url: str,
        *,
        timeout_sec: float | None = 120.0,
        max_wait_sec: float = 1800.0,
    ):
        self.base_url = base_url.rstrip("/")
        self.async_url = f"{self.base_url}/async"
        self.timeout = None if timeout_sec is None else float(timeout_sec)
        self.max_wait_sec = float(max_wait_sec)

    def launch_job_async(
        self,
        query: str,
        *,
        maxrec: int,
        dump_to_file: bool = False,
        output_format: str = "votable",
    ) -> _StaticTapJob:
        if dump_to_file:
            raise ValueError("Gaia working-catalog TAP results must remain in memory")
        output_format = str(output_format).strip().casefold()
        if output_format not in {"votable", "votable_plain"}:
            raise ValueError("Gaia working-catalog TAP transport requires a VOTable response")
        payload = {
            "REQUEST": "doQuery",
            "LANG": "ADQL",
            "FORMAT": output_format,
            "QUERY": query,
            "MAXREC": str(int(maxrec)),
            "PHASE": "RUN",
        }
        headers = {
            "Accept": "application/x-votable+xml, text/xml;q=0.9, */*;q=0.1",
            "User-Agent": "Grandgousier/0.7",
        }
        response = self._request(
            requests.post,
            self.async_url,
            stage="submission",
            data=payload,
            headers=headers,
            allow_redirects=False,
        )
        status_code = self._check_status(response, expected=303, stage="submission")
        response_headers = getattr(response, "headers", {})
        location = response_headers.get("Location") or response_headers.get("location")
        try:
            job = urlsplit(urljoin(f"{self.async_url}/", str(location or "")))
        except ValueError:
            raise TapJobError(stage="submission", http_status=status_code) from None
        job_path = job.path.rstrip("/")
        if not location or job.scheme not in {"http", "https"} or not job.netloc or not job_path:
            raise TapJobError(stage="submission", http_status=status_code)

        def resource(suffix: str = "") -> str:
            path = f"{job_path}{suffix}" if suffix else job.path
            return job._replace(path=path, fragment="").geturl()

        phase_url = resource("/phase")
        deadline = time.monotonic() + self.max_wait_sec
        phase = None
        while True:
            phase_response = self._request(
                requests.get,
                phase_url,
                stage="phase",
                phase=phase,
                headers=headers,
            )
            phase_status = self._check_status(
                phase_response, expected=200, stage="phase", phase=phase
            )
            try:
                observed = _tap_response_text(phase_response).strip().upper()
            except RuntimeError:
                raise TapJobError(stage="phase", phase=phase, http_status=phase_status) from None
            if observed not in TERMINAL_ERROR_PHASES | {
                "COMPLETED", "PENDING", "QUEUED", "EXECUTING", "SUSPENDED",
            }:
                raise TapJobError(stage="phase", phase=phase, http_status=phase_status)
            phase = observed
            if phase == "COMPLETED":
                break
            if phase in TERMINAL_ERROR_PHASES:
                summary, duration = parse_job_description(
                    self._diagnostic_body(resource(), headers), job_path=job_path
                )
                detail = parse_error_document(
                    self._diagnostic_body(resource("/error"), headers), job_path=job_path
                )
                raise TapJobError.terminal(phase, phase_status, summary, detail, duration)
            if time.monotonic() >= deadline:
                raise TapJobError(
                    stage="wait", category="wait_budget", phase=phase, http_status=phase_status
                )
            time.sleep(0.25)

        result_response = self._request(
            requests.get,
            resource("/results/result"),
            stage="result",
            phase=phase,
            headers=headers,
        )
        result_status = self._check_status(
            result_response, expected=200, stage="result", phase=phase
        )
        body = getattr(result_response, "content", b"") or b""
        try:
            if isinstance(body, str):
                body = body.encode(getattr(result_response, "encoding", None) or "utf-8")
            result_headers = getattr(result_response, "headers", {})
            parsed = _parse_tap_response(
                body,
                content_type=result_headers.get("Content-Type") or "",
                encoding=getattr(result_response, "encoding", None) or "utf-8-sig",
            )
        except _TapQueryStatusError:
            raise TapJobError(
                stage="result",
                category="server_error",
                phase=phase,
                http_status=result_status,
                server_detail=parse_error_document(body, job_path=job_path),
            ) from None
        except (RuntimeError, LookupError, ValueError):
            raise TapJobError(
                stage="result", category="response_error", phase=phase, http_status=result_status,
            ) from None
        if parsed.format == "csv" and len(parsed.rows) >= int(maxrec):
            parsed = _TapResponse(
                rows=parsed.rows,
                format=parsed.format,
                complete=False,
                query_status="MAXREC_REACHED",
            )
        return _StaticTapJob(parsed)

    def _request(self, method, url: str, *, stage: str, phase: str | None = None, **kwargs):
        try:
            return method(url, timeout=self.timeout, **kwargs)
        except (requests.exceptions.RequestException, ConnectionError, TimeoutError) as exc:
            category, status = _tap_transport_failure(exc) or ("transport_error", None)
            raise TapJobError(
                stage=stage, category=category, phase=phase, http_status=status
            ) from None

    @staticmethod
    def _check_status(response: Any, *, expected: int, stage: str, phase: str | None = None) -> int:
        status = _tap_http_status(response)
        if status != expected:
            raise TapJobError(
                stage=stage,
                category="http_error" if status is not None and status >= 400 else "protocol_error",
                phase=phase,
                http_status=status,
            )
        return expected

    def _diagnostic_body(self, url: str, headers: dict[str, str]) -> bytes:
        # The original phase failure wins over any HTTP, transport or parse
        # problem here. Diagnostics never follow redirects or follow XML links.
        timeout = 3.0 if self.timeout is None else min(3.0, self.timeout)
        deadline = time.monotonic() + timeout
        try:
            with requests.get(
                url, headers=headers, timeout=timeout, stream=True, allow_redirects=False,
            ) as response:
                if _tap_http_status(response) != 200:
                    return b""
                body = bytearray()
                for chunk in response.iter_content(chunk_size=2048):
                    if time.monotonic() >= deadline or len(body) + len(chunk) > MAX_DIAGNOSTIC_BYTES:
                        return b""
                    body.extend(chunk)
                return bytes(body)
        except Exception:  # noqa: BLE001 - diagnostic failures must not replace the job failure.
            return b""


def _tap_response_text(response: Any) -> str:
    text = getattr(response, "text", None)
    if isinstance(text, str):
        return text
    body = getattr(response, "content", b"") or b""
    if isinstance(body, str):
        return body
    try:
        return body.decode(getattr(response, "encoding", None) or "utf-8", errors="strict")
    except (LookupError, UnicodeDecodeError):
        raise RuntimeError("TAP async phase response was not valid text") from None


@dataclass
class _TapStatusResource:
    resource_type: str | None
    statuses: list[str] = field(default_factory=list)
    has_table: bool = False
    element: Any = None


def _tap_attribute(attributes: Mapping[str, Any], name: str) -> str | None:
    wanted = name.upper()
    for key, value in attributes.items():
        if _xml_local_name(str(key)) == wanted:
            return None if value is None else str(value)
    return None


class _TapQueryStatusTarget:
    """Streaming XML target that retains only result-resource status metadata."""

    def __init__(self) -> None:
        self._resources: list[_TapStatusResource] = []
        self._resource_stack: list[_TapStatusResource] = []

    def start(self, tag: str, attributes: Mapping[str, str]) -> None:
        local_name = _xml_local_name(tag)
        if local_name == "RESOURCE":
            resource_type = _tap_attribute(attributes, "type")
            self._resource_stack.append(
                _TapStatusResource(
                    resource_type=resource_type.strip().upper() if resource_type else None
                )
            )
            return
        if not self._resource_stack:
            return
        if local_name == "TABLE":
            self._resource_stack[-1].has_table = True
        elif local_name == "INFO":
            name = _tap_attribute(attributes, "name")
            if name and name.strip().casefold() == "query_status":
                value = _tap_attribute(attributes, "value")
                self._resource_stack[-1].statuses.append(
                    value.strip().upper() if value is not None else ""
                )

    def end(self, tag: str) -> None:
        if _xml_local_name(tag) != "RESOURCE":
            return
        resource = self._resource_stack.pop()
        self._resources.append(resource)

    def data(self, _data: str) -> None:
        return

    def close(self) -> tuple[_TapStatusResource, ...]:
        return tuple(self._resources)


    def resources(self) -> tuple[_TapStatusResource, ...]:
        return tuple(self._resources) + tuple(self._resource_stack)


def _tap_matching_status_resources(
    resources: Iterable[_TapStatusResource],
) -> list[_TapStatusResource]:
    resources = list(resources)
    typed_results = [
        resource for resource in resources if resource.resource_type == "RESULTS"
    ]
    if typed_results:
        return typed_results
    untyped_resources = [
        resource for resource in resources if resource.resource_type is None
    ]
    with_tables = [resource for resource in untyped_resources if resource.has_table]
    return with_tables or untyped_resources


def _resolve_tap_query_status(statuses: Iterable[str]) -> str | None:
    normalized = [str(status).strip().upper() for status in statuses]
    if not normalized:
        return None
    if "ERROR" in normalized:
        return "ERROR"
    overflow = next(
        (
            status
            for status in normalized
            if status in {
                "OVERFLOW",
                "MAXREC",
                "MAXREC_REACHED",
                "MAXREC EXCEEDED",
                "MAXREC_EXCEEDED",
            }
        ),
        None,
    )
    if overflow is not None:
        return overflow
    return next((status for status in normalized if status != "OK"), "OK")


def _tap_query_status_from_resources(
    resources: Iterable[_TapStatusResource],
) -> str | None:
    statuses = [
        status
        for resource in _tap_matching_status_resources(resources)
        for status in resource.statuses
    ]
    return _resolve_tap_query_status(statuses)


class _TapQueryStatusScanner:
    def __init__(self) -> None:
        self._target = _TapQueryStatusTarget()
        self._parser = ET.XMLParser(target=self._target)
        self._failed = False
        self._closed = False

    def _status(self) -> str | None:
        return _tap_query_status_from_resources(self._target.resources())

    @property
    def failed(self) -> bool:
        return self._failed

    def feed(self, chunk: bytes) -> str | None:
        if self._failed or self._closed:
            return None
        try:
            self._parser.feed(chunk)
        except (ET.ParseError, TypeError, ValueError):
            self._failed = True
            return None
        return self._status()

    def close(self) -> str | None:
        if self._failed:
            return None
        if not self._closed:
            try:
                self._parser.close()
            except (ET.ParseError, TypeError, ValueError):
                self._failed = True
                return None
            self._closed = True
        return self._status()


def _scan_tap_query_status(chunks: Iterable[bytes]) -> str | None:
    scanner = _TapQueryStatusScanner()
    for chunk in chunks:
        if chunk:
            scanner.feed(chunk)
    return scanner.close()


def _extract_tap_query_status(body: bytes) -> str | None:
    """Read QUERY_STATUS from the complete bounded result resource."""

    if body[:2] == b"\x1f\x8b":
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(body), mode="rb") as stream:
                return _scan_tap_query_status(
                    iter(lambda: stream.read(64 * 1024), b"")
                )
        except (EOFError, OSError):
            return None
    return _scan_tap_query_status(
        body[offset:offset + 64 * 1024] for offset in range(0, len(body), 64 * 1024)
    )


def _is_tap_result_subcontext(subcontext: Any) -> bool:
    path = str(subcontext).split("?", maxsplit=1)[0].rstrip("/")
    return path.endswith("/results/result")


class _TapResultResponseAdapter:
    """Capture QUERY_STATUS while leaving astroquery's result read untouched."""

    def __init__(self, response: Any, status_owner: Any):
        self._response = response
        self._status_owner = status_owner
        self._status_scanner = _TapQueryStatusScanner()
        self._compression: str | None = None
        self._gzip_prefix = bytearray()
        self._gzip_decompressor: Any = None
        self._gzip_member_complete = False
        self._gzip_full_body = False
        self._gzip_invalid = False

    def _publish_status(self, status: str | None) -> None:
        if status is not None:
            setattr(self._status_owner, "_grandgousier_query_status", status)

    def _feed_xml(self, chunk: bytes) -> None:
        status = self._status_scanner.feed(chunk)
        if self._status_scanner.failed:
            setattr(self._status_owner, "_grandgousier_query_status", None)
        else:
            self._publish_status(status)

    def _feed_gzip(self, chunk: bytes) -> None:
        pending = chunk
        while pending and not self._gzip_invalid:
            if self._gzip_decompressor is None:
                self._gzip_decompressor = zlib.decompressobj(16 + zlib.MAX_WBITS)
            try:
                decompressed = self._gzip_decompressor.decompress(
                    pending, max_length=64 * 1024
                )
            except zlib.error:
                self._gzip_invalid = True
                setattr(self._status_owner, "_grandgousier_query_status", None)
                return
            if decompressed:
                self._feed_xml(decompressed)
            if self._gzip_decompressor.unconsumed_tail:
                pending = self._gzip_decompressor.unconsumed_tail
            elif self._gzip_decompressor.eof:
                pending = self._gzip_decompressor.unused_data
                self._gzip_member_complete = True
                self._gzip_decompressor = None
            else:
                pending = b""

    def _finish(self) -> None:
        if self._compression is None:
            if self._gzip_prefix:
                self._compression = "plain"
                self._feed_xml(bytes(self._gzip_prefix))
                self._gzip_prefix.clear()
        if self._compression == "gzip":
            if self._gzip_full_body:
                return
            if self._gzip_decompressor is not None and not self._gzip_invalid:
                try:
                    decompressed = self._gzip_decompressor.flush()
                except zlib.error:
                    self._gzip_invalid = True
                    decompressed = b""
                if decompressed:
                    self._feed_xml(decompressed)
                if self._gzip_decompressor.eof:
                    self._gzip_member_complete = True
                else:
                    self._gzip_invalid = True
            if self._gzip_invalid or not self._gzip_member_complete:
                setattr(self._status_owner, "_grandgousier_query_status", None)
                return
        status = self._status_scanner.close()
        if self._status_scanner.failed:
            setattr(self._status_owner, "_grandgousier_query_status", None)
        else:
            self._publish_status(status)

    def _feed_body(self, body: bytes, *, full_read: bool) -> None:
        if self._compression == "plain":
            self._feed_xml(body)
            return
        if self._compression == "gzip":
            if not self._gzip_full_body:
                self._feed_gzip(body)
            return
        if full_read and body.startswith(b"\x1f\x8b"):
            self._compression = "gzip"
            self._gzip_full_body = True
            self._publish_status(_extract_tap_query_status(body))
            return

        needed = 2 - len(self._gzip_prefix)
        if needed > 0:
            take = min(needed, len(body))
            self._gzip_prefix.extend(body[:take])
            body = body[take:]
        if len(self._gzip_prefix) < 2:
            return
        prefix = bytes(self._gzip_prefix)
        self._gzip_prefix.clear()
        if prefix == b"\x1f\x8b":
            self._compression = "gzip"
            self._feed_gzip(prefix + body)
        else:
            self._compression = "plain"
            self._feed_xml(prefix + body)

    def read(self, *args, **kwargs):
        body = self._response.read(*args, **kwargs)
        if isinstance(body, str):
            body = body.encode(getattr(self._response, "encoding", None) or "utf-8")
        if isinstance(body, bytes):
            requested_size = args[0] if args else kwargs.get("size")
            full_read = requested_size is None or (
                isinstance(requested_size, int) and requested_size < 0
            )
            if body:
                self._feed_body(body, full_read=full_read)
            else:
                self._finish()
        return body

    def __getattr__(self, name: str) -> Any:
        return getattr(self._response, name)


class _TapJobConnectionAdapter:
    """Per-client/per-job wrapper for one astroquery TAP result response."""

    def __init__(self, connection_handler: Any):
        self._connection_handler = connection_handler
        self._grandgousier_query_status: str | None = None

    def execute_tapget(self, subcontext: Any, *args, **kwargs):
        response = self._connection_handler.execute_tapget(subcontext, *args, **kwargs)
        if _is_tap_result_subcontext(subcontext):
            return _TapResultResponseAdapter(response, self)
        return response

    def reset_query_status(self) -> None:
        self._grandgousier_query_status = None

    def __getattr__(self, name: str) -> Any:
        return getattr(self._connection_handler, name)


def _attach_tap_result_capture(job: Any) -> None:
    connection_handler = getattr(job, "connHandler", None)
    if connection_handler is None or not callable(
        getattr(connection_handler, "execute_tapget", None)
    ):
        return
    if isinstance(connection_handler, _TapJobConnectionAdapter):
        return
    try:
        job.connHandler = _TapJobConnectionAdapter(connection_handler)
    except Exception:  # noqa: BLE001 - test doubles may expose a read-only handler.
        return


_GAIA_TAP_COLUMNS = ("source_id", "ra", "dec", "phot_g_mean_mag")


def _tap_sync_response(
    sync_url: str,
    *,
    query: str,
    max_rows: int | None,
    timeout_sec: float | None,
) -> _TapResponse:
    payload = {
        "REQUEST": "doQuery",
        "LANG": "ADQL",
        "QUERY": query,
        "FORMAT": "csv",
    }
    if max_rows is not None:
        payload["MAXREC"] = str(int(max_rows))

    headers = {
        "Accept": "text/csv, text/plain;q=0.9, */*;q=0.1",
        "User-Agent": "Grandgousier/0.5.41.4",
    }
    response = requests.post(
        sync_url,
        data=payload,
        headers=headers,
        timeout=timeout_sec,
    )
    try:
        response.raise_for_status()
    except requests.HTTPError:
        status = getattr(response, "status_code", None)
        raise RuntimeError(f"TAP HTTP request failed (status {status})") from None

    body = response.content or b""
    if isinstance(body, str):
        body = body.encode(response.encoding or "utf-8")
    parsed = _parse_tap_response(
        body,
        content_type=response.headers.get("Content-Type") or "",
        encoding=response.encoding or "utf-8-sig",
    )
    if parsed.format == "csv" and max_rows is not None and len(parsed.rows) >= int(max_rows):
        # CSV does not carry TAP QUERY_STATUS.  If the transport cap is reached,
        # completeness cannot be proven, so the caller must try another provider.
        return _TapResponse(
            rows=parsed.rows,
            format=parsed.format,
            complete=False,
            query_status="MAXREC_REACHED",
        )
    return parsed


def _tap_sync_csv_query(
    sync_url: str,
    *,
    query: str,
    max_rows: int | None,
    timeout_sec: float | None,
) -> list[_TapCsvRow]:
    """Legacy row-list adapter; incomplete TAP responses raise instead of leaking rows."""

    response = _tap_sync_response(
        sync_url,
        query=query,
        max_rows=max_rows,
        timeout_sec=timeout_sec,
    )
    if not response.complete:
        status = response.query_status or "unknown status"
        raise _TapIncompleteResponseError(
            f"TAP {response.format} response is incomplete ({status})",
            query_status=response.query_status,
        )
    return response.rows


def _parse_tap_response(body: bytes, *, content_type: str, encoding: str) -> _TapResponse:
    media_type = content_type.split(";", maxsplit=1)[0].strip().lower()
    prefix = body.lstrip(b"\xef\xbb\xbf\x00\t\r\n ").lower()
    if not prefix:
        raise RuntimeError("TAP response is empty")
    if prefix.startswith((b"<!doctype html", b"<html", b"<head", b"<body")):
        raise RuntimeError("TAP endpoint returned HTML instead of catalog data")

    try:
        text = body.decode(encoding or "utf-8-sig", errors="strict").lstrip("\ufeff")
    except (LookupError, UnicodeDecodeError):
        text = None

    # A valid required CSV header is stronger evidence than a mislabeled MIME type.
    if text is not None and _csv_header_indices(text) is not None:
        return _parse_tap_csv(text)

    if prefix.startswith(b"<") or "xml" in media_type or "votable" in media_type:
        return _parse_tap_votable(body)
    if "csv" in media_type and text is not None:
        raise RuntimeError("TAP CSV response is missing required columns")
    raise RuntimeError("TAP response has an unknown or unsupported format")


def _csv_header_indices(text: str) -> dict[str, int] | None:
    try:
        header = next(csv.reader(io.StringIO(text), strict=True), None)
    except csv.Error:
        return None
    if not header:
        return None
    names = [(name or "").strip().casefold() for name in header]
    if len(names) != len(set(names)):
        return None
    if not set(_GAIA_TAP_COLUMNS).issubset(names):
        return None
    return {name: index for index, name in enumerate(names)}


def _parse_tap_csv(text: str) -> _TapResponse:
    reader = csv.reader(io.StringIO(text), strict=True)
    try:
        header = next(reader, None)
    except csv.Error:
        raise RuntimeError("TAP CSV response is malformed") from None
    if not header:
        raise RuntimeError("TAP CSV response has no header")
    names = [(name or "").strip().casefold() for name in header]
    if len(names) != len(set(names)):
        raise RuntimeError("TAP CSV response has duplicate column names")
    if not set(_GAIA_TAP_COLUMNS).issubset(names):
        raise RuntimeError("TAP CSV response is missing required columns")
    indices = {name: index for index, name in enumerate(names)}

    rows: list[_TapCsvRow] = []
    try:
        for values in reader:
            if not values:
                continue
            if len(values) != len(names):
                raise RuntimeError("TAP CSV response has a malformed row")
            rows.append(_tap_row_from_values(values, indices))
    except csv.Error:
        raise RuntimeError("TAP CSV response is malformed") from None
    return _TapResponse(rows=rows, format="csv", complete=True, query_status="OK")


def _tap_row_from_values(values: list[str], indices: dict[str, int]) -> _TapCsvRow:
    row = _TapCsvRow()
    for name in _GAIA_TAP_COLUMNS:
        raw_value = values[indices[name]].strip()
        if not raw_value:
            if name == "source_id":
                raise RuntimeError("TAP response contains an invalid source_id")
            row[name] = None
        elif name == "source_id":
            if re.fullmatch(r"[0-9]+", raw_value) is None:
                raise RuntimeError("TAP response contains an invalid source_id")
            # Keep Gaia's 64-bit key as the exact decimal text returned by TAP.
            row[name] = raw_value
        else:
            try:
                row[name] = float(raw_value)
            except ValueError:
                raise RuntimeError("TAP response contains an invalid numeric value") from None
    return row


def _xml_local_name(tag: str) -> str:
    return tag.rsplit("}", maxsplit=1)[-1].rsplit(":", maxsplit=1)[-1].upper()


def _iter_tap_resource_nodes(resource: ET.Element) -> Iterable[ET.Element]:
    for child in resource:
        if _xml_local_name(child.tag) == "RESOURCE":
            continue
        yield child
        yield from _iter_tap_resource_nodes(child)


def _tap_votable_status_resources(root: ET.Element) -> list[_TapStatusResource]:
    resources: list[_TapStatusResource] = []
    for element in root.iter():
        if _xml_local_name(element.tag) != "RESOURCE":
            continue
        resource_type = _tap_attribute(element.attrib, "type")
        resource = _TapStatusResource(
            resource_type=resource_type.strip().upper() if resource_type else None,
            element=element,
        )
        for node in _iter_tap_resource_nodes(element):
            local_name = _xml_local_name(node.tag)
            if local_name == "TABLE":
                resource.has_table = True
            elif local_name == "INFO":
                name = _tap_attribute(node.attrib, "name")
                if name and name.strip().casefold() == "query_status":
                    value = _tap_attribute(node.attrib, "value")
                    resource.statuses.append(
                        value.strip().upper() if value is not None else ""
                    )
        resources.append(resource)
    return resources


def _tap_votable_status_infos(
    resources: Iterable[_TapStatusResource],
) -> list[tuple[ET.Element, str]]:
    infos: list[tuple[ET.Element, str]] = []
    for resource in _tap_matching_status_resources(resources):
        for node in _iter_tap_resource_nodes(resource.element):
            if _xml_local_name(node.tag) != "INFO":
                continue
            name = _tap_attribute(node.attrib, "name")
            if not name or name.strip().casefold() != "query_status":
                continue
            value = _tap_attribute(node.attrib, "value")
            infos.append((node, value.strip().upper() if value is not None else ""))
    return infos


def _parse_tap_votable(body: bytes) -> _TapResponse:
    try:
        root = ET.fromstring(body)
    except (ET.ParseError, ValueError):
        raise RuntimeError("TAP XML response is malformed") from None
    if _xml_local_name(root.tag) != "VOTABLE":
        raise RuntimeError("TAP XML response is not a VOTable")

    status_resources = _tap_votable_status_resources(root)
    status_infos = _tap_votable_status_infos(status_resources)
    if not status_infos:
        raise RuntimeError("TAP VOTable is missing QUERY_STATUS")
    statuses = [status for _node, status in status_infos]
    status = _resolve_tap_query_status(statuses)
    if status == "ERROR":
        info = next(node for node, item in status_infos if item == "ERROR")
        detail = _sanitize_diagnostic_text(" ".join("".join(info.itertext()).split()))
        if not detail:
            detail = "service did not provide an error detail"
        raise _TapQueryStatusError(f"TAP VOTable QUERY_STATUS=ERROR: {detail}")
    if _is_tap_overflow_status(status):
        return _TapResponse(rows=[], format="votable", complete=False, query_status=status)
    if status != "OK":
        raise RuntimeError("TAP VOTable has an unsupported QUERY_STATUS")

    return _TapResponse(
        rows=_parse_votable_rows(root, body),
        format="votable",
        complete=True,
        query_status="OK",
    )


def _parse_votable_rows(root: ET.Element, body: bytes) -> list[_TapCsvRow]:
    tables = [
        node
        for node in root.iter()
        if _xml_local_name(node.tag) == "TABLE"
        and any(_xml_local_name(child.tag) == "DATA" for child in node)
    ]
    if len(tables) != 1:
        raise RuntimeError("TAP VOTable must contain exactly one result table")
    table = tables[0]
    fields = [child for child in table if _xml_local_name(child.tag) == "FIELD"]
    names = [
        (field.attrib.get("name") or field.attrib.get("ID") or "").strip().casefold()
        for field in fields
    ]
    if len(names) != len(set(names)) or not set(_GAIA_TAP_COLUMNS).issubset(names):
        raise RuntimeError("TAP VOTable is missing required or has duplicate columns")
    indices = {name: index for index, name in enumerate(names)}
    data = next(child for child in table if _xml_local_name(child.tag) == "DATA")
    tabledata = next(
        (child for child in data if _xml_local_name(child.tag) == "TABLEDATA"),
        None,
    )
    if tabledata is not None:
        rows: list[_TapCsvRow] = []
        for tr in tabledata:
            if _xml_local_name(tr.tag) != "TR":
                continue
            values = [child.text or "" for child in tr if _xml_local_name(child.tag) == "TD"]
            if len(values) != len(fields):
                raise RuntimeError("TAP VOTable contains a malformed row")
            rows.append(_tap_row_from_values(values, indices))
        return rows

    # TABLEDATA is common for Gaia TAP mirrors.  Astropy handles the other legal
    # serializations (BINARY/BINARY2); source_id is converted directly to decimal text.
    return _parse_votable_binary(body)


def _parse_votable_binary(body: bytes) -> list[_TapCsvRow]:
    try:
        root = ET.fromstring(body)
        if any(
            _xml_local_name(node.tag) == "STREAM"
            and any(name.rsplit("}", maxsplit=1)[-1].casefold() == "href" for name in node.attrib)
            for node in root.iter()
        ):
            raise ValueError("external VOTable streams are unsupported")
        from astropy.io.votable import parse as parse_votable

        votable = parse_votable(io.BytesIO(body), verify="exception")
        tables = list(votable.iter_tables())
        if len(tables) != 1:
            raise ValueError("expected one result table")
        table = tables[0].to_table(use_names_over_ids=True)
        names = [str(name).strip().casefold() for name in table.colnames]
        if len(names) != len(set(names)) or not set(_GAIA_TAP_COLUMNS).issubset(names):
            raise ValueError("required columns are missing or duplicated")
        indices = {name: index for index, name in enumerate(names)}
        rows: list[_TapCsvRow] = []
        for record in table:
            values = []
            for name in _GAIA_TAP_COLUMNS:
                value = record[table.colnames[indices[name]]]
                if getattr(value, "mask", False):
                    values.append("")
                else:
                    values.append(str(value))
            rows.append(_tap_row_from_values(values, {name: i for i, name in enumerate(_GAIA_TAP_COLUMNS)}))
        return rows
    except Exception:  # noqa: BLE001 - sanitize all parser failures; exception text may echo response data.
        raise RuntimeError("TAP VOTable binary data could not be parsed") from None


def _sanitize_diagnostic_text(value: str) -> str:
    value = re.sub(r"https?://\S+", "[URL omitted]", value, flags=re.IGNORECASE)
    value = re.sub(
        r"(?i)\b(password|passwd|token|api[_ -]?key|authorization|credential)"
        r"(\s*[:=]\s*|\s+)(?:(?:bearer|basic)\s+)?[^\s,;]+",
        r"\1=[REDACTED]",
        value,
    )
    value = re.sub(r"[\x00-\x1f\x7f]+", " ", value)
    value = re.sub(r"\s+", " ", value).strip()
    if "<" in value or ">" in value:
        return "service returned an error"
    return value[:240]


class _GaiaAllProvidersFailed(RuntimeError):
    def __init__(self, failures: dict[str, str]):
        self.failures = dict(failures)
        details = "; ".join(f"{name}={message}" for name, message in self.failures.items())
        super().__init__(f"all Gaia TAP providers failed: {details}")


class GaiaWorkingCatalogFetchError(RuntimeError):
    """Sanitized failure; no partial working catalog is retained or returned."""

    def __init__(self, diagnostics: dict[str, Any]):
        self.diagnostics = dict(diagnostics)
        super().__init__("Gaia working-catalog fetch failed; no partial catalog returned")


def plan_gaia_working_catalog_coverage(
    cones: Iterable[tuple[float, float, float]], *, max_radius_deg: float
) -> dict[str, Any]:
    """Return the JSON-safe, bounded TAP cover for the supplied padded footprints."""
    radius_limit = _gaia_working_radius_limit(max_radius_deg)
    return _plan_gaia_working_coverage(_normalise_working_cones(cones), radius_limit)


async def fetch_gaia_working_catalog(
    cones: Iterable[_GaiaCone],
    *,
    max_radius_deg: float,
    providers: Sequence[_GaiaTapProvider] | None = None,
    mag_limit: float | None = None,
    maxrec: int = GAIA_WORKING_CATALOG_DEFAULT_MAXREC,
    max_subdivision_depth: int = 12,
    max_physical_parts: int = 4096,
    gaia_timeout_sec: float = 120.0,
    require_complete_coverage: bool = False,
) -> tuple[GaiaWorkingCatalog, dict[str, Any]]:
    """Fetch an in-memory Gaia catalog for selected spherical footprints.

    ``cones`` contains already-selected ``(ra_deg, dec_deg, radius_deg)`` footprints.
    With ``mag_limit=None`` the acquisition has no G predicate, so faint neighbors
    and sources with missing G can be used without making them photometry targets.
    No frame selection, database session, persistence, or filesystem output is used.
    One logical field query uses one enclosing spherical cap when possible, or a
    bounded group of caps within ``max_radius_deg``. Each cap is fetched sequentially.
    OVERFLOW/MAXREC or a confirmed server statement timeout splits that cap into
    disjoint declination bands. Overlapping cover groups are deduplicated by source_id.

    The default MAXREC is intentionally high (200,000) and remains configurable.
    Diagnostics count one logical field query separately from physical spatial
    parts; provider retries are counted in ``provider_attempts``. All diagnostics
    contain only JSON-safe scalars/lists/dicts.
    With ``require_complete_coverage=True``, every accepted TAP part requires
    ``QUERY_STATUS=OK`` captured from the TAP result response. Protocol probes
    may accept status-less rows only with ``require_complete_coverage=False`` and
    mark the resulting coverage as unproven.
    """

    radius_limit = _gaia_working_radius_limit(max_radius_deg)
    try:
        raw_cones = list(cones)
    except TypeError:
        raise ValueError("cones must be an iterable of (ra_deg, dec_deg, radius_deg)") from None
    selected_cones = _normalise_working_cones(raw_cones)
    coverage_plan = _plan_gaia_working_coverage(selected_cones, radius_limit)
    if isinstance(maxrec, bool) or not isinstance(maxrec, (int, np.integer)) or maxrec <= 0:
        raise ValueError("maxrec must be a positive integer")
    if (
        isinstance(max_subdivision_depth, bool)
        or not isinstance(max_subdivision_depth, (int, np.integer))
        or max_subdivision_depth < 1
        or max_subdivision_depth > 24
    ):
        raise ValueError("max_subdivision_depth must be an integer from 1 through 24")
    if (
        isinstance(max_physical_parts, bool)
        or not isinstance(max_physical_parts, (int, np.integer))
        or max_physical_parts <= 0
    ):
        raise ValueError("max_physical_parts must be a positive integer")
    if mag_limit is not None:
        try:
            mag_limit = float(mag_limit)
        except (TypeError, ValueError):
            raise ValueError("mag_limit must be finite when provided") from None
        if not math.isfinite(mag_limit):
            raise ValueError("mag_limit must be finite when provided")
    if isinstance(gaia_timeout_sec, bool):
        raise TypeError("gaia_timeout_sec must be finite and positive")
    try:
        gaia_timeout_sec = float(gaia_timeout_sec)
    except (TypeError, ValueError):
        raise ValueError("gaia_timeout_sec must be finite and positive") from None
    if not math.isfinite(gaia_timeout_sec) or gaia_timeout_sec <= 0:
        raise ValueError("gaia_timeout_sec must be finite and positive")

    maxrec = int(maxrec)
    max_subdivision_depth = int(max_subdivision_depth)
    max_physical_parts = int(max_physical_parts)
    diagnostics: dict[str, Any] = {
        "logical_queries": 1,
        "physical_parts": 0,
        "provider_attempts": 0,
        "overflow_splits": 0,
        "statement_timeout_splits": 0,
        "rows_received": 0,
        "unique_sources": 0,
        "maxrec": maxrec,
        "max_subdivision_depth": max_subdivision_depth,
        "max_physical_parts": max_physical_parts,
        "gaia_timeout_sec": gaia_timeout_sec,
        "raw_cones": len(raw_cones),
        "unique_footprints": len(selected_cones),
        "coverage_plan": coverage_plan,
        "providers_used": [],
        "provider_failures": [],
        "provider_failures_omitted": 0,
        "overflow_events": [],
        "partial_rows_discarded": False,
        "coverage_complete": True,
    }
    rows_by_id: dict[str, tuple[float, float, float]] = {}
    catalog: GaiaWorkingCatalog | None = None
    succeeded = False
    try:
        ordered_providers = list(providers) if providers is not None else (
            _build_gaia_working_catalog_providers(gaia_timeout_sec)
        )
        if not ordered_providers:
            raise RuntimeError("no async Gaia TAP providers configured")

        pending: list[tuple[_GaiaCone, _GaiaDecBand, int]] = [
            ((ra, dec, radius), (None, None), 0)
            for ra, dec, radius in reversed(coverage_plan["covering_cones"])
        ]
        while pending:
            if diagnostics["physical_parts"] + len(pending) > max_physical_parts:
                diagnostics["split_limit_reached"] = "max_physical_parts"
                raise RuntimeError("maximum physical Gaia TAP part count exceeded")
            cone, band, depth = pending.pop()
            result = await _query_gaia_working_catalog_part(
                ordered_providers,
                cone=cone,
                band=band,
                mag_limit=mag_limit,
                maxrec=maxrec,
                diagnostics=diagnostics,
                require_complete_coverage=require_complete_coverage,
            )
            table_columns = _working_catalog_table_columns(result)
            if table_columns is not None:
                try:
                    diagnostics["rows_received"] += len(result)
                    _merge_working_catalog_table_rows(rows_by_id, table_columns)
                finally:
                    _release_working_catalog_result(result)
                continue
            if isinstance(result, list):
                try:
                    diagnostics["rows_received"] += len(result)
                    _merge_working_catalog_rows(rows_by_id, result)
                finally:
                    _release_working_catalog_result(result)
                continue
            if not isinstance(result, str) or result not in {"overflow", "statement_timeout"}:
                raise TypeError("Gaia TAP provider returned an unsupported result representation")
            if depth >= max_subdivision_depth:
                diagnostics["split_limit_reached"] = "max_subdivision_depth"
                raise RuntimeError("Gaia TAP part still exceeds limits at maximum split depth")
            children = _split_gaia_dec_band(cone, band)
            if children is None:
                diagnostics["split_limit_reached"] = "spatial_resolution"
                raise RuntimeError("Gaia TAP part cannot be safely reduced")
            pending.extend((cone, child, depth + 1) for child in reversed(children))
            diagnostics[f"{result}_splits"] += 1

        catalog = GaiaWorkingCatalog._from_unique_rows(rows_by_id)
        diagnostics["unique_sources"] = len(catalog)
        succeeded = True
        return catalog, diagnostics
    except Exception as exc:  # noqa: BLE001 - discard partial rows and expose only sanitized diagnostics.
        diagnostics["partial_rows_discarded"] = True
        diagnostics["coverage_complete"] = False
        diagnostics["failure_type"] = type(exc).__name__
    finally:
        rows_by_id.clear()
        if not succeeded and catalog is not None:
            catalog.close()
    # Don't attach a provider/parser traceback that might retain its partial result.
    raise GaiaWorkingCatalogFetchError(diagnostics) from None


def _build_bounded_astroquery_client(
    TapPlus: Any, *, url: str, timeout_sec: float | None
) -> Any:
    if timeout_sec is None:
        return TapPlus(url=url, use_names_over_ids=True)
    try:
        timeout = float(timeout_sec)
    except (TypeError, ValueError):
        raise ValueError("Gaia TAP timeout must be finite and positive") from None
    if not math.isfinite(timeout) or timeout <= 0:
        raise ValueError("Gaia TAP timeout must be finite and positive")

    from astroquery.utils.tap.conn.tapconn import TapConn

    parsed = urlsplit(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("Gaia TAP provider URL must be an HTTP(S) URL")
    try:
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
    except ValueError:
        raise ValueError("Gaia TAP provider URL has an invalid port") from None
    path_parts = [part for part in parsed.path.split("/") if part]
    if not path_parts:
        server_context, tap_context = "", ""
    elif len(path_parts) == 1:
        server_context, tap_context = f"/{path_parts[0]}", ""
    else:
        server_context = "/" + "/".join(path_parts[:-1])
        tap_context = f"/{path_parts[-1]}"

    connection_handler = _AstroqueryBoundedConnectionHandler(
        parsed.hostname,
        port,
        port if parsed.scheme == "https" else 443,
        timeout,
    )
    tap_connection = TapConn(
        ishttps=parsed.scheme == "https",
        host=parsed.hostname,
        server_context=server_context,
        tap_context=tap_context,
        port=port,
        sslport=port if parsed.scheme == "https" else 443,
        connhandler=connection_handler,
    )
    result_capture = _TapJobConnectionAdapter(tap_connection)
    client = TapPlus(
        url=url,
        connhandler=result_capture,
        use_names_over_ids=True,
    )
    setattr(client, "_grandgousier_result_capture", result_capture)
    setattr(client, "_grandgousier_timeout_handler", connection_handler)
    return client


def _build_gaia_working_catalog_providers(timeout_sec: float) -> list[_GaiaTapProvider]:
    """Return the ordered astroquery TAP providers for working-catalog acquisition."""

    try:
        from astroquery.utils.tap.core import TapPlus
    except Exception as exc:  # pragma: no cover - environment dependent
        raise RuntimeError(
            "Gaia working-catalog acquisition requires astroquery. Install it with: "
            "python -m pip install astroquery"
        ) from exc

    # Keep the default path on the installed astroquery/Astropy TAP and result
    # handling.  Providers are tried sequentially per bounded spatial part;
    # construction itself performs no query or filesystem operation.
    endpoints = (
        ("gaia_esac", "https://gea.esac.esa.int/tap-server/tap"),
        ("gaia_aip", "https://gaia.aip.de/tap"),
        ("gaia_ari", "https://gaia.ari.uni-heidelberg.de/tap"),
    )
    return [
        _GaiaTapProvider(
            name=name,
            client=_build_bounded_astroquery_client(
                TapPlus,
                url=url,
                timeout_sec=timeout_sec,
            ),
        )
        for name, url in endpoints
    ]


def _normalise_working_cones(
    cones: Iterable[tuple[float, float, float]],
) -> list[tuple[float, float, float]]:
    try:
        requested = list(cones)
    except TypeError:
        raise ValueError("cones must be an iterable of (ra_deg, dec_deg, radius_deg)") from None
    normalized: set[tuple[float, float, float]] = set()
    for cone in requested:
        try:
            values = tuple(cone)
        except TypeError:
            raise ValueError("each Gaia cone must contain RA, Dec, and radius") from None
        if len(values) != 3 or any(isinstance(value, (bool, np.bool_)) for value in values):
            raise ValueError("each Gaia cone must contain numeric RA, Dec, and radius")
        try:
            ra, dec, radius = (float(value) for value in values)
        except (TypeError, ValueError, OverflowError):
            raise ValueError("each Gaia cone must contain numeric RA, Dec, and radius") from None
        if not all(math.isfinite(value) for value in (ra, dec, radius)):
            raise ValueError("Gaia cone coordinates and radius must be finite")
        if dec < -90.0 or dec > 90.0 or radius <= 0.0 or radius > 180.0:
            raise ValueError("Gaia cone Dec must be within [-90, 90] and radius within (0, 180]")
        ra %= 360.0
        dec = 0.0 if dec == 0.0 else dec
        # Modulo can round a very small negative RA up to 360.0.
        normalized.add((0.0 if ra == 360.0 else ra, dec, radius))
    return sorted(normalized)


def _gaia_working_radius_limit(max_radius_deg: float) -> float:
    if isinstance(max_radius_deg, (bool, np.bool_)):
        raise TypeError("max_radius_deg must be finite and positive")
    try:
        limit = float(max_radius_deg)
    except (TypeError, ValueError, OverflowError):
        raise ValueError("max_radius_deg must be finite and positive") from None
    if not math.isfinite(limit) or limit <= 0.0:
        raise ValueError("max_radius_deg must be finite and positive")
    return min(180.0, limit)


def _plan_gaia_working_coverage(
    selected_cones: list[_GaiaCone], radius_limit: float
) -> dict[str, Any]:
    if not selected_cones:
        raise ValueError("at least one selected Gaia cone is required")
    if any(radius > radius_limit for _ra, _dec, radius in selected_cones):
        raise ValueError("an individual Gaia cone exceeds max_radius_deg")

    groups = [selected_cones]
    caps: list[_GaiaCone] = []
    while groups:
        group = groups.pop()
        centers = _unit_sky_vectors(
            np.asarray([ra for ra, _dec, _radius in group], dtype=np.float64),
            np.asarray([dec for _ra, dec, _radius in group], dtype=np.float64),
        )
        cap = _enclose_gaia_working_group(group, centers)
        if cap[2] <= radius_limit:
            caps.append(cap)
            continue
        if len(caps) + len(groups) + 2 > _GAIA_MAX_COVER_GROUPS or len(group) == 1:
            raise ValueError("aggregate Gaia field footprint exceeds the bounded cover plan")
        # Partition memberships by the widest Cartesian axis, not wrapped longitude.
        # Every accepted group must independently prove its complete coverage.
        axis = max(range(3), key=lambda index: max(centers[:, index]) - min(centers[:, index]))
        ordered = [group[i] for i in sorted(range(len(group)), key=lambda i: centers[i, axis])]
        mid = len(ordered) // 2
        groups.extend((ordered[mid:], ordered[:mid]))

    return {
        "strategy": "bounded_spherical_caps_v1",
        "covering_cones": [list(cap) for cap in sorted(set(caps))],
        "split_strategy": "cap_declination_bands_v1",
    }


def _enclose_gaia_working_group(cones: list[_GaiaCone], centers: np.ndarray) -> _GaiaCone:
    ra, dec, _radius = cones[0]
    if all(
        other_dec == dec and (other_ra == ra or abs(dec) == 90.0)
        for other_ra, other_dec, _ in cones
    ):
        # Identical directions need no numerical inflation and can use the exact limit.
        return (0.0 if abs(dec) == 90.0 else ra, dec, max(radius for _, _, radius in cones))

    centroid_norm = float(np.linalg.norm(centers.mean(axis=0)))
    if not math.isfinite(centroid_norm) or centroid_norm <= 32.0 * np.finfo(np.float64).eps:
        raise ValueError("aggregate Gaia field footprint geometry is indeterminate")
    try:
        ra, dec, nominal_radius = _combine_cones(cones)
    except Exception:  # noqa: BLE001 - no TAP request without a proved finite cap.
        raise ValueError("aggregate Gaia field footprint geometry is indeterminate") from None
    if not all(map(math.isfinite, (ra, dec, nominal_radius))) or not (
        0.0 <= ra <= 360.0 and -90.0 <= dec <= 90.0 and nominal_radius > 0.0
    ):
        raise ValueError("aggregate Gaia field footprint geometry is indeterminate")

    # Certify against the exact round-trippable literals that will appear in ADQL.
    ra = float(_gaia_adql_number(ra)) % 360.0
    dec = float(_gaia_adql_number(dec))
    radius = nominal_radius
    for other_ra, other_dec, other_radius in cones:
        if other_dec == dec and (other_ra == ra or abs(dec) == 90.0):
            radius = max(radius, other_radius)
            continue
        separation = _gaia_cover_separation_deg(ra, dec, other_ra, other_dec)
        guarded = math.nextafter(separation + other_radius + _GAIA_ANGLE_GUARD_DEG, math.inf)
        radius = max(radius, guarded)
    # A 180-degree circle is the whole sphere; nothing beyond it needs to be covered.
    return ra, dec, float(_gaia_adql_number(min(180.0, radius)))


def _gaia_cover_separation_deg(ra1: float, dec1: float, ra2: float, dec2: float) -> float:
    delta_ra = math.radians(math.remainder(ra2 - ra1, 360.0))
    dec1_rad, dec2_rad = math.radians(dec1), math.radians(dec2)
    cos1 = 0.0 if abs(dec1) == 90.0 else math.cos(dec1_rad)
    cos2 = 0.0 if abs(dec2) == 90.0 else math.cos(dec2_rad)
    sin1, sin2 = math.sin(dec1_rad), math.sin(dec2_rad)
    cos_delta = math.cos(delta_ra)
    # atan2(|cross|, dot) is well conditioned even close to coincidence/antipodes.
    cross = math.hypot(cos2 * math.sin(delta_ra), cos1 * sin2 - sin1 * cos2 * cos_delta)
    dot = sin1 * sin2 + cos1 * cos2 * cos_delta
    return math.degrees(math.atan2(cross, dot))


def _working_catalog_table_columns(rows: Any) -> tuple[Any, ...] | None:
    """Return working-catalog columns without materialising Astropy Row objects."""

    column_names = getattr(rows, "colnames", None)
    if column_names is None:
        return None
    try:
        if not set(GAIA_WORKING_CATALOG_COLUMNS).issubset(column_names):
            return None
        columns = tuple(rows[name] for name in GAIA_WORKING_CATALOG_COLUMNS)
        row_count = len(rows)
        if any(len(column) != row_count for column in columns):
            return None
    except (IndexError, KeyError, TypeError, ValueError):
        return None
    return columns


def _release_working_catalog_result(result: Any) -> None:
    clear = getattr(result, "clear", None)
    if callable(clear):
        clear()
        return
    columns = getattr(result, "columns", None)
    clear_columns = getattr(columns, "clear", None)
    if callable(clear_columns):
        clear_columns()


def _normalise_working_catalog_source_id(source_id_value: Any) -> str:
    if isinstance(source_id_value, bytes):
        try:
            source_id_value = source_id_value.decode("ascii")
        except UnicodeDecodeError:
            raise ValueError("TAP response contains an invalid Gaia source_id") from None
    if isinstance(source_id_value, (int, np.integer)) and not isinstance(
        source_id_value, (bool, np.bool_)
    ):
        source_id = str(int(source_id_value))
    elif isinstance(source_id_value, str):
        source_id = source_id_value.strip()
    else:
        raise TypeError("TAP response contains an invalid Gaia source_id")
    if re.fullmatch(r"[0-9]+", source_id) is None:
        raise ValueError("TAP response contains an invalid Gaia source_id")
    return source_id


def _normalise_working_catalog_source_column(column: Any) -> list[str]:
    values = np.ma.asarray(column)
    if values.ndim != 1:
        raise TypeError("TAP response contains an invalid Gaia source_id")
    mask = np.ma.getmaskarray(values)
    if values.dtype.kind in "iu":
        if np.any(mask):
            raise TypeError("TAP response contains an invalid Gaia source_id")
        if values.dtype.kind == "i" and np.any(values.data < 0):
            raise ValueError("TAP response contains an invalid Gaia source_id")
        return np.asarray(values.data).astype(str).tolist()
    return [
        _normalise_working_catalog_source_id(value)
        for value in values
    ]


def _normalise_working_catalog_column(column: Any, *, required: bool) -> np.ndarray:
    values = np.ma.asarray(column)
    if values.ndim != 1:
        raise ValueError("TAP response contains an invalid Gaia position")
    if values.dtype.kind in "biuf":
        mask = np.ma.getmaskarray(values)
        if required and np.any(mask):
            raise ValueError("TAP response contains an invalid Gaia position")
        numbers = np.asarray(values.data, dtype=np.float64).copy()
        invalid = ~np.isfinite(numbers)
        if required and np.any(invalid):
            raise ValueError("TAP response contains an invalid Gaia position")
        if not required:
            numbers[mask | invalid] = math.nan
        numbers[numbers == 0.0] = 0.0
        return numbers

    numbers = np.empty(len(values), dtype=np.float64)
    for index, value in enumerate(values):
        number = _working_numeric_value(value, required=required)
        numbers[index] = math.nan if number is None else number
    return numbers


def _normalise_working_catalog_table_rows(
    columns: tuple[Any, ...],
) -> Iterable[tuple[str, float, float, float]]:
    source_column, ra_column, dec_column, g_column = columns
    source_ids = _normalise_working_catalog_source_column(source_column)
    ra_values = _normalise_working_catalog_column(ra_column, required=True) % 360.0
    dec_values = _normalise_working_catalog_column(dec_column, required=True)
    if np.any((dec_values < -90.0) | (dec_values > 90.0)):
        raise ValueError("TAP response contains an invalid Gaia position")
    g_values = _normalise_working_catalog_column(g_column, required=False)
    return zip(source_ids, ra_values, dec_values, g_values, strict=True)


def _merge_working_catalog_table_rows(
    rows_by_id: dict[str, tuple[float, float, float]],
    columns: tuple[Any, ...],
) -> None:
    for source_id, ra, dec, g_mag in _normalise_working_catalog_table_rows(columns):
        candidate = (float(ra), float(dec), float(g_mag))
        previous = rows_by_id.get(source_id)
        if previous is None or _working_row_order(candidate) < _working_row_order(previous):
            rows_by_id[source_id] = candidate


def _normalise_working_catalog_row(row: Any) -> tuple[str, float, float, float]:
    source_id = _normalise_working_catalog_source_id(
        _working_row_value(row, "source_id")
    )

    ra = _working_numeric_value(_working_row_value(row, "ra"), required=True)
    dec = _working_numeric_value(_working_row_value(row, "dec"), required=True)
    g_mag = _working_numeric_value(_working_row_value(row, "phot_g_mean_mag"), required=False)
    if dec is None or dec < -90.0 or dec > 90.0:
        raise ValueError("TAP response contains an invalid Gaia position")
    return source_id, float(ra) % 360.0, dec, float(g_mag) if g_mag is not None else math.nan


def _working_row_value(row: Any, name: str) -> Any:
    if isinstance(row, Mapping):
        return row.get(name)
    try:
        return row[name]
    except (KeyError, IndexError, TypeError, ValueError):
        return None


def _working_numeric_value(value: Any, *, required: bool) -> float | None:
    if value is None or np.ma.is_masked(value):
        if required:
            raise ValueError("TAP response contains an invalid Gaia position")
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        if required:
            raise ValueError("TAP response contains an invalid Gaia position") from None
        return None
    if not math.isfinite(number):
        if required:
            raise ValueError("TAP response contains an invalid Gaia position")
        return None
    return 0.0 if number == 0.0 else number


def _working_row_order(row: tuple[float, float, float]) -> tuple[float, float, bool, float]:
    ra, dec, g_mag = row
    has_no_g_mag = not math.isfinite(g_mag)
    return ra, dec, has_no_g_mag, 0.0 if has_no_g_mag else g_mag


def _merge_working_catalog_rows(
    rows_by_id: dict[str, tuple[float, float, float]], rows: Iterable[Any]
) -> None:
    for row in rows:
        source_id, ra, dec, g_mag = _normalise_working_catalog_row(row)
        candidate = (ra, dec, g_mag)
        previous = rows_by_id.get(source_id)
        if previous is None or _working_row_order(candidate) < _working_row_order(previous):
            rows_by_id[source_id] = candidate


def _working_sky_sep_arcsec(
    ra1_deg: float, dec1_deg: float, ra2_deg: float, dec2_deg: float
) -> float:
    """Return a pair separation using the existing detection-QC haversine formula."""

    ra1 = math.radians(ra1_deg)
    dec1 = math.radians(dec1_deg)
    ra2 = math.radians(ra2_deg)
    dec2 = math.radians(dec2_deg)
    delta_ra = (ra1 - ra2 + math.pi) % (2.0 * math.pi) - math.pi
    delta_dec = dec1 - dec2
    haversine = math.sin(delta_dec / 2.0) ** 2 + math.cos(dec1) * math.cos(dec2) * math.sin(
        delta_ra / 2.0
    ) ** 2
    haversine = min(1.0, max(0.0, haversine))
    return math.degrees(2.0 * math.asin(math.sqrt(haversine))) * 3600.0


def _unit_sky_vectors(ra_deg: np.ndarray, dec_deg: np.ndarray) -> np.ndarray:
    ra_rad = np.deg2rad(np.remainder(ra_deg, 360.0))
    dec_rad = np.deg2rad(dec_deg)
    cos_dec = np.cos(dec_rad)
    return np.column_stack((cos_dec * np.cos(ra_rad), cos_dec * np.sin(ra_rad), np.sin(dec_rad)))


def _gaia_adql_number(value: float) -> str:
    return format(value, ".17g")


def _build_gaia_working_catalog_adql(
    *,
    table_name: str,
    cone: _GaiaCone,
    mag_limit: float | None,
    band: _GaiaDecBand = (None, None),
) -> str:
    point = ", ".join(map(_gaia_adql_number, cone))
    predicates = [
        f"CONTAINS(POINT('ICRS', ra, dec), CIRCLE('ICRS', {point})) = 1",
    ]
    lower, upper = band
    if lower is not None:
        predicates.append(f"dec >= {_gaia_adql_number(lower)}")
    if upper is not None:
        predicates.append(f"dec < {_gaia_adql_number(upper)}")
    if mag_limit is not None:
        predicates.append(f"phot_g_mean_mag <= {_gaia_adql_number(mag_limit)}")
    return (
        f"SELECT {', '.join(GAIA_WORKING_CATALOG_COLUMNS)}\n"
        f"FROM {table_name}\n"
        f"WHERE {' AND '.join(predicates)}"
    )


def _split_gaia_dec_band(
    cone: _GaiaCone, band: _GaiaDecBand
) -> tuple[_GaiaDecBand, _GaiaDecBand] | None:
    _ra, dec, radius = cone
    lower, upper = band
    true_lower = max(-90.0, dec - radius) if lower is None else lower
    true_upper = min(90.0, dec + radius) if upper is None else upper
    mid = true_lower + (true_upper - true_lower) / 2.0
    if min(mid - true_lower, true_upper - mid) <= _GAIA_ANGLE_GUARD_DEG:
        return None
    # At every interior latitude of the cap there is an interior point on its
    # central meridian, so this cut strictly reduces *both* effective regions.
    # Only interior bounds become predicates; the cap retains its inclusive
    # exterior, including any pole, and no RA seam predicates are needed.
    return (lower, mid), (mid, upper)


def _async_tap_kwargs(method: Any, *, maxrec: int) -> dict[str, Any]:
    try:
        signature = inspect.signature(method)
    except (TypeError, ValueError):
        return {"maxrec": maxrec, "dump_to_file": False, "output_format": "votable"}
    parameters = signature.parameters
    accepts_kwargs = any(item.kind == inspect.Parameter.VAR_KEYWORD for item in parameters.values())
    kwargs: dict[str, Any] = {}
    if "maxrec" in parameters or accepts_kwargs:
        kwargs["maxrec"] = maxrec
    else:
        raise RuntimeError("async TAP provider does not accept the configured MAXREC")
    if "dump_to_file" in parameters or accepts_kwargs:
        kwargs["dump_to_file"] = False
    if "output_format" in parameters or accepts_kwargs:
        kwargs["output_format"] = "votable"
    return kwargs


async def _call_async_tap(method: Any, query: str, kwargs: dict[str, Any]) -> Any:
    if inspect.iscoroutinefunction(method):
        result = await method(query, **kwargs)
    else:
        result = await asyncio.to_thread(method, query, **kwargs)
    if inspect.isawaitable(result):
        return await result
    return result


async def _call_async_job_results(job: Any) -> Any:
    get_results = getattr(job, "get_results", None)
    if not callable(get_results):
        raise TypeError("async TAP job does not expose get_results")
    if inspect.iscoroutinefunction(get_results):
        result = await get_results()
    else:
        result = await asyncio.to_thread(get_results)
    if inspect.isawaitable(result):
        return await result
    return result


def _tap_result_status(job: Any, results: Any = None) -> str | None:
    captured_status = getattr(job, "_grandgousier_query_status", None)
    if captured_status is None:
        captured_status = getattr(
            getattr(job, "connHandler", None),
            "_grandgousier_query_status",
            None,
        )
    if captured_status is not None:
        return str(captured_status).strip().upper()
    objects = (
        getattr(job, "response", None),
        job,
        getattr(job, "connHandler", None),
        getattr(results, "meta", None),
        results,
    )
    for value in objects:
        if isinstance(value, Mapping):
            for key, status in value.items():
                if str(key).strip().casefold() == "query_status":
                    if isinstance(status, Mapping):
                        status = status.get("value")
                    return str(status).strip().upper()
        else:
            status = getattr(value, "query_status", None)
            if status is not None:
                return str(status).strip().upper()
    return None


def _tap_job_phase(job: Any) -> str | None:
    """Read a completed astroquery UWS phase without issuing another request."""

    get_phase = getattr(job, "get_phase", None)
    if callable(get_phase):
        try:
            phase = get_phase(update=False)
        except TypeError:
            try:
                phase = get_phase()
            except Exception:  # noqa: BLE001 - status probing must not replace a query failure.
                phase = None
        except Exception:  # noqa: BLE001 - status probing must not replace a query failure.
            phase = None
        if phase is not None:
            return str(phase).strip().upper()
    for name in ("phase", "_phase"):
        phase = getattr(job, name, None)
        if phase is not None:
            return str(phase).strip().upper()
    return None


def _is_tap_overflow_status(status: str | None) -> bool:
    return status in {"OVERFLOW", "MAXREC", "MAXREC_REACHED", "MAXREC EXCEEDED", "MAXREC_EXCEEDED"}


def _tap_exception_status(exc: Exception) -> str | None:
    status = getattr(exc, "query_status", None)
    if status is not None:
        normalized = str(status).strip().upper()
        if normalized in {"OK", "ERROR"} or _is_tap_overflow_status(normalized):
            return normalized
    match = re.search(
        r"\bQUERY_STATUS\s*=\s*(OVERFLOW|MAXREC(?:_REACHED|\s+EXCEEDED)?)\b",
        str(exc),
        flags=re.IGNORECASE,
    )
    return match.group(1).upper().replace(" ", "_") if match else None


def _record_provider_failure(diagnostics: dict[str, Any], provider_name: str, exc: Exception) -> None:
    failures = diagnostics["provider_failures"]
    if len(failures) >= 100:
        diagnostics["provider_failures_omitted"] += 1
        return
    category, status = _tap_transport_failure(exc) or ("provider_error", None)
    tap = exc if isinstance(exc, TapJobError) else None
    failures.append(
        {
            "provider": safe_server_message(provider_name)[:240] or "unnamed provider",
            "error": _format_provider_failure(exc),
            "category": tap.category if tap else category,
            "stage": tap.stage if tap else "provider",
            "phase": tap.phase if tap else None,
            "http_status": tap.http_status if tap else status,
            "server_error_code": tap.server_error_code if tap else None,
            "server_message": tap.server_message if tap else None,
            "executionduration": tap.executionduration if tap else None,
        }
    )


async def _query_gaia_working_catalog_part(
    providers: Sequence[_GaiaTapProvider],
    *,
    cone: _GaiaCone,
    band: _GaiaDecBand,
    mag_limit: float | None,
    maxrec: int,
    diagnostics: dict[str, Any],
    require_complete_coverage: bool,
) -> Any | Literal["overflow", "statement_timeout"]:
    diagnostics["physical_parts"] += 1
    part_number = diagnostics["physical_parts"]

    def overflow(provider_name: str, status: str | None) -> Literal["overflow"]:
        diagnostics["overflow_events"].append(
            {"part": part_number, "provider": provider_name, "query_status": status}
        )
        _append_once(diagnostics["providers_used"], provider_name)
        return "overflow"

    for provider in providers:
        provider_name = _sanitize_diagnostic_text(str(provider.name)) or "unnamed provider"
        client = provider.client
        method = getattr(client, "launch_job_async", None)
        if not callable(method):
            method = getattr(client, "launch_job", None)
        if not callable(method):
            _record_provider_failure(
                diagnostics,
                provider_name,
                RuntimeError("TAP provider does not expose a supported launch method"),
            )
            continue
        diagnostics["provider_attempts"] += 1
        rows = None
        results = None
        try:
            result_capture = getattr(client, "_grandgousier_result_capture", None)
            if result_capture is not None:
                reset_query_status = getattr(result_capture, "reset_query_status", None)
                if callable(reset_query_status):
                    reset_query_status()
            begin_request_budget = getattr(client, "_grandgousier_timeout_handler", None)
            if begin_request_budget is not None:
                begin_request_budget = getattr(begin_request_budget, "begin_request_budget", None)
                if callable(begin_request_budget):
                    begin_request_budget()
            query = _build_gaia_working_catalog_adql(
                table_name=provider.table_name, cone=cone, band=band, mag_limit=mag_limit
            )
            job = await _call_async_tap(method, query, _async_tap_kwargs(method, maxrec=maxrec))
            status = _tap_result_status(job)
            if _is_tap_overflow_status(status):
                return overflow(provider_name, status)
            if status == "ERROR":
                raise _TapQueryStatusError("TAP async job reports QUERY_STATUS=ERROR")
            if require_complete_coverage and status is not None and status != "OK":
                raise _TapQueryStatusError("TAP async job reports an unsupported QUERY_STATUS")

            response = getattr(job, "response", None)
            if isinstance(response, _TapResponse) and not response.complete:
                raise _TapIncompleteResponseError(
                    "TAP response is incomplete",
                    query_status=response.query_status,
                )

            _attach_tap_result_capture(job)
            results = await _call_async_job_results(job)
            job_status = _tap_result_status(job)
            result_status = _tap_result_status(None, results)
            if "ERROR" in (job_status, result_status):
                raise _TapQueryStatusError("TAP async result reports QUERY_STATUS=ERROR")
            for status in (result_status, job_status):
                if _is_tap_overflow_status(status):
                    return overflow(provider_name, status)
            status = result_status or job_status
            if status == "ERROR":
                raise _TapQueryStatusError("TAP async result reports QUERY_STATUS=ERROR")
            if require_complete_coverage and status != "OK":
                raise _TapQueryStatusError("TAP async result reports an unsupported QUERY_STATUS")
            phase = _tap_job_phase(job)
            if phase is not None and phase != "COMPLETED":
                raise _TapIncompleteResponseError(
                    "TAP async job did not reach COMPLETED",
                    query_status=phase,
                )
            response = getattr(job, "response", None)
            if isinstance(response, _TapResponse) and not response.complete:
                raise _TapIncompleteResponseError(
                    "TAP response is incomplete",
                    query_status=response.query_status,
                )

            table_columns = _working_catalog_table_columns(results)
            if table_columns is not None:
                result_length = len(results)
                if result_length >= maxrec and status != "OK":
                    return overflow(provider_name, "MAXREC_REACHED")
                if result_length > maxrec:
                    raise _TapIncompleteResponseError(
                        "Gaia TAP response exceeded MAXREC despite reporting success"
                    )
            else:
                rows = []
                for row in results:
                    rows.append(row)
                    if len(rows) > maxrec:
                        break
                if len(rows) >= maxrec and status != "OK":
                    return overflow(provider_name, "MAXREC_REACHED")
                if len(rows) > maxrec:
                    raise _TapIncompleteResponseError(
                        "Gaia TAP response exceeded MAXREC despite reporting success"
                    )
            if status != "OK":
                if require_complete_coverage:
                    raise _TapIncompleteResponseError(
                        "Gaia TAP response has no explicit QUERY_STATUS=OK"
                    )
                diagnostics["coverage_complete"] = False
            if isinstance(response, _TapResponse) and response.format != "votable":
                if require_complete_coverage:
                    raise _TapIncompleteResponseError(
                        "Gaia TAP response does not prove a complete bounded result"
                    )
                diagnostics["coverage_complete"] = False
            _append_once(diagnostics["providers_used"], provider_name)
            return results if table_columns is not None else rows
        except Exception as exc:  # noqa: BLE001 - providers are isolated and failures are sanitized.
            if rows is not None:
                rows.clear()
            if results is not None:
                _release_working_catalog_result(results)
            if isinstance(exc, TapJobError) and exc.category == "statement_timeout":
                _record_provider_failure(diagnostics, provider_name, exc)
                return "statement_timeout"
            is_transport_failure = _tap_transport_failure(exc) is not None or (
                isinstance(exc, TapJobError)
                and exc.category in {
                    "http_error", "read_timeout", "transport_timeout", "transport_error",
                }
            )
            if not is_transport_failure:
                status = _tap_exception_status(exc)
                if _is_tap_overflow_status(status):
                    return overflow(provider_name, status)
            _record_provider_failure(diagnostics, provider_name, exc)
    raise _GaiaAllProvidersFailed({"all": "async TAP provider request failed"})


def _append_once(values: list[str], value: str) -> None:
    if value not in values:
        values.append(value)


def query_gaia_for_frames(
    session: Session,
    *,
    catalog_name: str = "gaia_dr3",
    frame_ids: list[int] | None = None,
    instrument: str | None = None,
    instrument_unit_id: int | None = None,
    only_wcs_ok: bool = True,
    margin_arcmin: float = 1.0,
    mag_limit: float | None = None,
    max_rows_per_frame: int = 50000,
    query_mode: str = "per_frame",
    max_radius_deg: float | None = None,
    gaia_timeout_sec: float | None = 120.0,
    match: bool = False,
    match_margin_pix: float = 2.0,
    limit_frames: int | None = None,
    dry_run: bool = False,
) -> GaiaQueryResult:
    """Query Gaia DR3 cone catalogs for selected frame footprints and insert catalog_sources.

    This function intentionally depends on astroquery only at runtime. Grandgousier can be
    installed and used for local catalogs without astroquery; this command fails with a clear
    message if the optional dependency is absent.
    """

    if frame_ids is not None and not frame_ids:
        raise ValueError("An explicit frame_ids selection must not be empty")

    providers = _build_gaia_tap_providers(gaia_timeout_sec)

    if margin_arcmin < 0:
        raise ValueError("margin_arcmin must be non-negative")
    if max_rows_per_frame <= 0:
        raise ValueError("max_rows_per_frame must be positive")
    if max_radius_deg is not None and max_radius_deg <= 0:
        raise ValueError("max_radius_deg must be positive when provided")
    query_mode = (query_mode or "per_frame").strip().lower()
    if query_mode not in {"per_frame", "frame_union"}:
        raise ValueError("query_mode must be one of: per_frame, frame_union")

    result = GaiaQueryResult(dry_run=dry_run, catalog_name=catalog_name, query_mode=query_mode, effective_query_mode=query_mode)
    frames = _select_frames(
        session,
        frame_ids=frame_ids,
        instrument=instrument,
        instrument_unit_id=instrument_unit_id,
        only_wcs_ok=only_wcs_ok,
        limit=limit_frames,
    )
    result.selected_frames = len(frames)

    if query_mode == "frame_union":
        _query_gaia_for_frame_union(
            session,
            providers,
            frames=frames,
            result=result,
            margin_arcmin=margin_arcmin,
            mag_limit=mag_limit,
            max_rows=max_rows_per_frame,
            max_radius_deg=max_radius_deg,
        )
        if not dry_run:
            session.commit()
        if match and not dry_run and result.failed_frames == 0 and result.inserted_or_updated > 0:
            match_result = match_catalog_to_frames(
                session,
                catalog_name=catalog_name,
                frame_ids=frame_ids,
                instrument=instrument,
                instrument_unit_id=instrument_unit_id,
                only_wcs_ok=only_wcs_ok,
                margin_pix=match_margin_pix,
                limit_frames=limit_frames,
                limit_sources=None,
                dry_run=False,
            )
            result.linked = match_result.linked
        return result

    for frame in tqdm(frames, desc="Querying Gaia DR3", unit="frame"):
        path = Path(frame.raw_path)
        if not path.exists():
            result.skipped_missing_file += 1
            continue
        try:
            footprint, reason = _frame_cone_for_frame_diagnostic(frame, margin_arcmin=margin_arcmin)
            if footprint is None:
                _record_failed_footprint(result, frame, reason or "unknown")
                continue
            center_ra, center_dec, radius_deg = footprint
            if max_radius_deg is not None and radius_deg > max_radius_deg:
                result.skipped_oversized_cones += 1
                _record_failed_footprint(result, frame, "oversized_cone")
                continue
            table, provider_name, provider_failures = _query_gaia_cone(
                providers,
                center_ra_deg=center_ra,
                center_dec_deg=center_dec,
                radius_deg=radius_deg,
                mag_limit=mag_limit,
                max_rows=max_rows_per_frame,
            )
            _record_query_provider(result, provider_name, provider_failures)
            result.queried_frames += 1
            result.queried_cones += 1
            result.read_rows += len(table)
            if len(table) >= int(max_rows_per_frame):
                result.row_limit_reached_cones += 1
            rows = [_gaia_row_to_catalog_source(row, catalog_name=catalog_name) for row in table]
            if rows and not dry_run:
                _upsert_catalog_sources(session, rows)
                result.inserted_or_updated += len(rows)
        except _GaiaAllProvidersFailed as exc:
            result.query_provider_failures.update(exc.failures)
            _record_failed_footprint(result, frame, "gaia_query_all_providers_failed")
        except Exception as exc:
            _record_failed_footprint(result, frame, f"exception:{type(exc).__name__}")

    if not dry_run:
        session.commit()

    if match and not dry_run and result.failed_frames == 0:
        match_result = match_catalog_to_frames(
            session,
            catalog_name=catalog_name,
            frame_ids=frame_ids,
            instrument=instrument,
            instrument_unit_id=instrument_unit_id,
            only_wcs_ok=only_wcs_ok,
            margin_pix=match_margin_pix,
            limit_frames=limit_frames,
            limit_sources=None,
            dry_run=False,
        )
        result.linked = match_result.linked
    return result



def _query_gaia_for_frame_union(
    session: Session,
    providers: list[_GaiaTapProvider],
    *,
    frames: list[Frame],
    result: GaiaQueryResult,
    margin_arcmin: float,
    mag_limit: float | None,
    max_rows: int,
    max_radius_deg: float | None,
) -> None:
    cones: list[tuple[float, float, float]] = []
    for frame in tqdm(frames, desc="Computing Gaia footprint", unit="frame"):
        path = Path(frame.raw_path)
        if not path.exists():
            result.skipped_missing_file += 1
            continue
        footprint, reason = _frame_cone_for_frame_diagnostic(frame, margin_arcmin=margin_arcmin)
        if footprint is None:
            _record_failed_footprint(result, frame, reason or "unknown")
            continue
        cones.append(footprint)

    if not cones:
        return

    center_ra, center_dec, radius_deg = _combine_cones(cones)
    if max_radius_deg is not None and radius_deg > max_radius_deg:
        # A wide multi-night archive can exceed the safety radius even when each
        # individual full-frame footprint is valid.  Falling back to spatial
        # clusters preserves the safety guard without exploding into one Gaia
        # request per frame for repeated pointings.
        result.effective_query_mode = "frame_clusters"
        clusters, oversized = _cluster_cones(cones, max_radius_deg=float(max_radius_deg))
        result.skipped_oversized_cones += len(oversized)
        result.failed_frames += len(oversized)
        if oversized:
            result.failed_footprint_reasons["oversized_individual_cone"] = (
                result.failed_footprint_reasons.get("oversized_individual_cone", 0) + len(oversized)
            )
        for cluster in clusters:
            _query_gaia_cone_group(
                session,
                providers,
                cones=cluster,
                result=result,
                mag_limit=mag_limit,
                max_rows=max_rows,
            )
        return

    _query_gaia_cone_group(
        session,
        providers,
        cones=cones,
        result=result,
        mag_limit=mag_limit,
        max_rows=max_rows,
    )



def _query_gaia_cone_group(
    session: Session,
    providers: list[_GaiaTapProvider],
    *,
    cones: list[tuple[float, float, float]],
    result: GaiaQueryResult,
    mag_limit: float | None,
    max_rows: int,
) -> None:
    if not cones:
        return
    center_ra, center_dec, radius_deg = _combine_cones(cones)
    try:
        table, provider_name, provider_failures = _query_gaia_cone(
            providers,
            center_ra_deg=center_ra,
            center_dec_deg=center_dec,
            radius_deg=radius_deg,
            mag_limit=mag_limit,
            max_rows=max_rows,
        )
        _record_query_provider(result, provider_name, provider_failures)
        result.queried_frames += len(cones)
        result.queried_cones += 1
        result.read_rows += len(table)
        if len(table) >= int(max_rows):
            result.row_limit_reached_cones += 1
        rows = [_gaia_row_to_catalog_source(row, catalog_name=result.catalog_name) for row in table]
        if rows and not result.dry_run:
            _upsert_catalog_sources(session, rows)
            result.inserted_or_updated += len(rows)
    except _GaiaAllProvidersFailed as exc:
        result.query_provider_failures.update(exc.failures)
        result.failed_frames += len(cones)
        reason = "gaia_query_all_providers_failed"
        result.failed_footprint_reasons[reason] = result.failed_footprint_reasons.get(reason, 0) + len(cones)
    except Exception as exc:
        result.failed_frames += len(cones)
        reason = f"gaia_query_exception:{type(exc).__name__}"
        result.failed_footprint_reasons[reason] = result.failed_footprint_reasons.get(reason, 0) + len(cones)


def _cluster_cones(
    cones: list[tuple[float, float, float]], *, max_radius_deg: float
) -> tuple[list[list[tuple[float, float, float]]], list[tuple[float, float, float]]]:
    """Greedily group repeated/nearby frame footprints under a safe cone radius."""

    clusters: list[list[tuple[float, float, float]]] = []
    oversized: list[tuple[float, float, float]] = []
    for cone in cones:
        if float(cone[2]) > float(max_radius_deg):
            oversized.append(cone)
            continue
        best_index = None
        best_radius = None
        for idx, cluster in enumerate(clusters):
            candidate = cluster + [cone]
            _ra, _dec, radius = _combine_cones(candidate)
            if radius <= max_radius_deg and (best_radius is None or radius < best_radius):
                best_index = idx
                best_radius = radius
        if best_index is None:
            clusters.append([cone])
        else:
            clusters[best_index].append(cone)
    return clusters, oversized

def _combine_cones(cones: list[tuple[float, float, float]]) -> tuple[float, float, float]:
    if not cones:
        raise ValueError("cannot combine an empty cone list")
    if len(cones) == 1:
        return cones[0]

    centers = SkyCoord([ra for ra, _dec, _r in cones] * u.deg, [dec for _ra, dec, _r in cones] * u.deg, frame="icrs")
    cart = centers.cartesian
    center = SkyCoord(
        x=float(cart.x.value.mean()),
        y=float(cart.y.value.mean()),
        z=float(cart.z.value.mean()),
        representation_type="cartesian",
        frame="icrs",
    ).icrs
    center_sph = center.spherical
    center_coord = SkyCoord(center_sph.lon, center_sph.lat, frame="icrs")
    radius_deg = max(
        float(center_coord.separation(SkyCoord(ra * u.deg, dec * u.deg, frame="icrs")).deg) + float(radius)
        for ra, dec, radius in cones
    )
    return float(center_sph.lon.deg) % 360.0, float(center_sph.lat.deg), radius_deg


def _configure_gaia_timeout(Gaia, timeout_sec: float | None) -> None:
    if timeout_sec is None:
        return
    try:
        timeout = float(timeout_sec)
    except Exception:
        return
    if timeout <= 0:
        return
    for attr in ("TIMEOUT", "timeout"):
        if hasattr(Gaia, attr):
            try:
                setattr(Gaia, attr, timeout)
            except Exception:
                pass
    tap = getattr(Gaia, "_tap", None)
    if tap is not None and hasattr(tap, "timeout"):
        try:
            tap.timeout = timeout
        except Exception:
            pass


def _record_failed_footprint(result: GaiaQueryResult, frame: Frame, reason: str) -> None:
    result.failed_frames += 1
    result.failed_footprint_reasons[reason] = result.failed_footprint_reasons.get(reason, 0) + 1
    if len(result.sample_failed_footprints) < 10:
        result.sample_failed_footprints.append(
            {
                "frame_id": getattr(frame, "frame_id", None),
                "raw_path": getattr(frame, "raw_path", None),
                "reason": reason,
                "ra_center_deg": _finite_float(getattr(frame, "ra_center_deg", None)),
                "dec_center_deg": _finite_float(getattr(frame, "dec_center_deg", None)),
                "instrument_unit_id": getattr(frame, "instrument_unit_id", None),
            }
        )


def _frame_cone_for_frame(frame: Frame, *, margin_arcmin: float) -> tuple[float, float, float] | None:
    cone, _reason = _frame_cone_for_frame_diagnostic(frame, margin_arcmin=margin_arcmin)
    return cone


def _frame_cone_for_frame_diagnostic(
    frame: Frame, *, margin_arcmin: float
) -> tuple[tuple[float, float, float] | None, str | None]:
    """Return a Gaia cone and, on failure, a compact diagnostic reason.

    For catalog bootstrapping the most robust center is the already indexed
    pointing center from ``frames.ra_center_deg/dec_center_deg``.  FITS WCS is
    still useful for the footprint radius, but it must not be a hard precondition:
    valid RoboPhot rows can have DB centers even when Astropy WCS footprint
    construction is fragile.
    """

    path = Path(frame.raw_path)
    if not path.exists():
        return None, "missing_file"

    try:
        with fits.open(path, memmap=False) as hdul:
            header = hdul[0].header
    except Exception as exc:
        return None, f"header_read_failed:{type(exc).__name__}"

    # Prefer the DB center.  Header CRVAL/ALPHA/DELTA are fallbacks only: CRVAL is
    # a WCS reference point, not necessarily the center of the image.
    center = _frame_center_from_indexed_columns(frame)
    center_source = "db_center"
    if center is None:
        center = _frame_center_from_header(header)
        center_source = "crval"
    if center is None:
        center = _frame_center_from_target_header(header)
        center_source = "target_header"
    if center is None:
        return None, "missing_center"

    radius_result = _radius_from_header_or_wcs(frame, path, header, margin_arcmin=margin_arcmin)
    if radius_result[0] is None:
        return None, radius_result[1] or "missing_radius"
    radius_deg = radius_result[0]
    if not math.isfinite(radius_deg) or radius_deg <= 0:
        return None, "invalid_radius"

    ra, dec = center
    if not math.isfinite(ra) or not math.isfinite(dec) or not (-90.0 <= dec <= 90.0):
        return None, f"invalid_center:{center_source}"
    return (ra % 360.0, dec, radius_deg), None


def _radius_from_header_or_wcs(
    frame: Frame, path: Path, header: fits.Header, *, margin_arcmin: float
) -> tuple[float | None, str | None]:
    naxis1 = _positive_int(header.get("NAXIS1"))
    naxis2 = _positive_int(header.get("NAXIS2"))
    if naxis1 is None or naxis2 is None:
        return None, "missing_shape"

    pixel_scale_arcsec = _header_pixel_scale_arcsec(header) or _frame_pixel_scale_arcsec(frame, header=header)
    if pixel_scale_arcsec is not None and pixel_scale_arcsec > 0:
        half_diagonal_pix = 0.5 * math.hypot(float(naxis1), float(naxis2))
        return half_diagonal_pix * pixel_scale_arcsec / 3600.0 + margin_arcmin / 60.0, None

    # If no header/profile scale is available, try a full WCS footprint radius.  The
    # center from WCS is intentionally ignored by the caller.
    try:
        cone = _frame_cone(path, margin_arcmin=margin_arcmin)
    except Exception:
        cone = None
    if cone is not None:
        return cone[2], None

    return None, "missing_scale"


def _positive_int(value: Any) -> int | None:
    try:
        n = int(value)
    except Exception:
        return None
    return n if n > 0 else None


def _frame_center_from_indexed_columns(frame: Frame) -> tuple[float, float] | None:
    ra = _finite_float(getattr(frame, "ra_center_deg", None))
    dec = _finite_float(getattr(frame, "dec_center_deg", None))
    if ra is None or dec is None:
        return None
    if not (-90.0 <= dec <= 90.0):
        return None
    return ra % 360.0, dec


def _frame_center_from_target_header(header: fits.Header) -> tuple[float, float] | None:
    """Parse common target-pointing keywords as a last-resort catalog center.

    RoboPhot headers often contain ALPHA/DELTA in sexagesimal form.  CRVAL is
    preferred, but using these target coordinates is better than producing no
    Gaia query at all for bootstrapping an identity catalog.
    """

    ra_value = header.get("ALPHA") or header.get("RA") or header.get("OBJCTRA")
    dec_value = header.get("DELTA") or header.get("DEC") or header.get("OBJCTDEC")
    if ra_value is None or dec_value is None:
        return None
    try:
        coord = SkyCoord(str(ra_value), str(dec_value), unit=(u.hourangle, u.deg), frame="icrs")
    except Exception:
        try:
            coord = SkyCoord(str(ra_value), str(dec_value), unit=(u.deg, u.deg), frame="icrs")
        except Exception:
            return None
    ra = float(coord.ra.deg) % 360.0
    dec = float(coord.dec.deg)
    if not math.isfinite(ra) or not math.isfinite(dec) or not (-90.0 <= dec <= 90.0):
        return None
    return ra, dec


def _frame_pixel_scale_arcsec(frame: Frame, *, header: fits.Header | None = None) -> float | None:
    unit = getattr(frame, "instrument_unit", None)
    value = _finite_float(getattr(unit, "pixel_scale_arcsec", None)) if unit is not None else None
    if value is not None:
        return _apply_binning(value, header)
    config = getattr(unit, "config_json", None) if unit is not None else None
    if isinstance(config, dict):
        value = _finite_float(config.get("pixel_scale_arcsec"))
        if value is not None:
            return _apply_binning(value, header)
    return None


def _frame_center_from_header(header: fits.Header) -> tuple[float, float] | None:
    ra = _finite_float(header.get("CRVAL1"))
    dec = _finite_float(header.get("CRVAL2"))
    if ra is None or dec is None:
        return None
    if not (-90.0 <= dec <= 90.0):
        return None
    return ra % 360.0, dec


def _header_pixel_scale_arcsec(header: fits.Header) -> float | None:
    # Prefer the solved WCS matrix.  For binned RoboPhot frames this correctly
    # yields the post-binning scale (about 1.3 arcsec/pix), while the instrument
    # profile stores the unbinned nominal scale (about 0.65 arcsec/pix).
    cd11 = _finite_float(header.get("CD1_1"))
    cd12 = _finite_float(header.get("CD1_2"))
    cd21 = _finite_float(header.get("CD2_1"))
    cd22 = _finite_float(header.get("CD2_2"))
    scales: list[float] = []
    if cd11 is not None and cd21 is not None:
        scales.append(math.hypot(cd11, cd21) * 3600.0)
    if cd12 is not None and cd22 is not None:
        scales.append(math.hypot(cd12, cd22) * 3600.0)
    scales = [v for v in scales if math.isfinite(v) and v > 0]
    if scales:
        return sum(scales) / len(scales)

    # Fall back to CDELT if present.
    cdelt1 = _finite_float(header.get("CDELT1"))
    cdelt2 = _finite_float(header.get("CDELT2"))
    scales = [abs(v) * 3600.0 for v in (cdelt1, cdelt2) if v is not None and math.isfinite(v) and v != 0]
    if scales:
        return sum(scales) / len(scales)
    return None


def _apply_binning(pixel_scale_arcsec: float, header: fits.Header | None) -> float:
    if header is None:
        return pixel_scale_arcsec
    binning = _finite_float(header.get("BINNING"))
    if binning is None or binning <= 0:
        bx = _finite_float(header.get("XBINNING") or header.get("XBIN"))
        by = _finite_float(header.get("YBINNING") or header.get("YBIN"))
        vals = [v for v in (bx, by) if v is not None and v > 0]
        if vals:
            binning = sum(vals) / len(vals)
    if binning is None or binning <= 1:
        return pixel_scale_arcsec
    return pixel_scale_arcsec * binning


def _finite_float(value: Any) -> float | None:
    try:
        x = float(value)
    except Exception:
        return None
    if not math.isfinite(x):
        return None
    return x


def _frame_cone(path: Path, *, margin_arcmin: float) -> tuple[float, float, float] | None:
    with fits.open(path, memmap=False) as hdul:
        header = hdul[0].header
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", FITSFixedWarning)
        wcs = WCS(header)
    if not wcs.has_celestial:
        return None
    naxis1 = int(header.get("NAXIS1", 0) or 0)
    naxis2 = int(header.get("NAXIS2", 0) or 0)
    if naxis1 <= 0 or naxis2 <= 0:
        return None
    center_x = (naxis1 - 1) / 2.0
    center_y = (naxis2 - 1) / 2.0
    center_ra, center_dec = wcs.pixel_to_world_values(center_x, center_y)
    corners = [(0, 0), (naxis1 - 1, 0), (0, naxis2 - 1), (naxis1 - 1, naxis2 - 1)]
    corner_ra, corner_dec = wcs.pixel_to_world_values(
        [x for x, _ in corners],
        [y for _, y in corners],
    )
    c0 = SkyCoord(float(center_ra) * u.deg, float(center_dec) * u.deg, frame="icrs")
    cc = SkyCoord(corner_ra * u.deg, corner_dec * u.deg, frame="icrs")
    radius_deg = float(max(c0.separation(cc).deg)) + margin_arcmin / 60.0
    if not math.isfinite(radius_deg) or radius_deg <= 0:
        return None
    return float(center_ra) % 360.0, float(center_dec), radius_deg


def _build_gaia_tap_providers(timeout_sec: float | None) -> list[_GaiaTapProvider]:
    """Build an ordered public Gaia DR3 TAP provider chain.

    Public mirrors are queried through explicit synchronous TAP/CSV requests.
    This avoids provider/client-specific VOTable problems while preserving the
    same Gaia DR3 source identifiers and column semantics.  ESAC remains the
    final astroquery-backed fallback.
    """

    try:
        from astroquery.gaia import Gaia
    except Exception as exc:  # pragma: no cover - environment dependent
        raise RuntimeError(
            "query-gaia-for-frames requires astroquery. Install it with: "
            "python -m pip install astroquery"
        ) from exc

    providers: list[_GaiaTapProvider] = [
        _GaiaTapProvider(
            name="gaia_aip_csv",
            client=_HttpCsvTapClient("https://gaia.aip.de/tap", timeout_sec=timeout_sec),
        ),
        _GaiaTapProvider(
            name="gaia_ari_csv",
            client=_HttpCsvTapClient("https://gaia.ari.uni-heidelberg.de/tap", timeout_sec=timeout_sec),
        ),
    ]

    _configure_gaia_timeout(Gaia, timeout_sec)
    providers.append(_GaiaTapProvider(name="gaia_esac", client=Gaia))
    return providers


def _record_query_provider(
    result: GaiaQueryResult,
    provider_name: str,
    provider_failures: dict[str, str],
) -> None:
    result.query_provider_failures.update(provider_failures)
    if result.query_provider is None:
        result.query_provider = provider_name
    elif result.query_provider != provider_name:
        result.query_provider = "mixed"


def _format_provider_failure(exc: Exception) -> str:
    name = type(exc).__name__[:64]
    if isinstance(exc, TapJobError):
        suffix = f": {exc.server_message}" if exc.server_message else ""
        return f"{name}: {exc}{suffix}"
    if transport := _tap_transport_failure(exc):
        category, status = transport
        detail = f"HTTP status {status}" if category == "http_error" else category
        return f"{name}: {detail}"
    message = str(exc)
    safe_runtime_prefixes = (
        "TAP HTTP request failed",
        "TAP response",
        "TAP CSV",
        "TAP VOTable",
        "TAP XML",
        "TAP endpoint",
    )
    has_safe_detail = isinstance(
        exc,
        (
            _TapQueryStatusError,
            _TapIncompleteResponseError,
        ),
    ) or (isinstance(exc, RuntimeError) and message.startswith(safe_runtime_prefixes))
    detail = (
        safe_server_message(message)[:240]
        if has_safe_detail
        else "provider request or response failed"
    )
    return f"{name}: {detail}"


def _tap_http_status(response: Any) -> int | None:
    status = getattr(response, "status_code", None)
    return status if type(status) is int and 100 <= status <= 599 else None


def _tap_transport_failure(exc: Exception) -> tuple[str, int | None] | None:
    if isinstance(exc, requests.HTTPError):
        return "http_error", _tap_http_status(exc.response)
    if isinstance(exc, requests.exceptions.ReadTimeout):
        return "read_timeout", None
    if isinstance(exc, (requests.Timeout, TimeoutError)):
        return "transport_timeout", None
    if isinstance(exc, (requests.exceptions.RequestException, ConnectionError)):
        return "transport_error", None
    return None


def _query_gaia_cone(
    providers: list[_GaiaTapProvider],
    *,
    center_ra_deg: float,
    center_dec_deg: float,
    radius_deg: float,
    mag_limit: float | None,
    max_rows: int,
):
    if not providers:
        raise RuntimeError("no Gaia TAP providers configured")

    failures: dict[str, str] = {}
    for provider in providers:
        query = _build_gaia_cone_adql(
            table_name=provider.table_name,
            center_ra_deg=center_ra_deg,
            center_dec_deg=center_dec_deg,
            radius_deg=radius_deg,
            mag_limit=mag_limit,
            max_rows=max_rows,
        )
        try:
            job = _launch_tap_job(provider.client, query=query, max_rows=max_rows)
            rows = job.get_results()
            response = getattr(job, "response", None)
            if not isinstance(response, _TapResponse) and len(rows) >= max_rows:
                raise _TapIncompleteResponseError(
                    "TAP response reached MAXREC without a completeness status"
                )
            return rows, provider.name, failures
        except Exception as exc:
            failures[provider.name] = _format_provider_failure(exc)

    raise _GaiaAllProvidersFailed(failures)


def _launch_tap_job(client: Any, *, query: str, max_rows: int):
    """Launch a small public TAP query with broad astroquery compatibility."""

    launch_sync = getattr(client, "launch_job", None)
    if callable(launch_sync):
        try:
            return launch_sync(query, maxrec=max_rows)
        except TypeError:
            return launch_sync(query)

    launch_async = getattr(client, "launch_job_async", None)
    if callable(launch_async):
        try:
            return launch_async(query, maxrec=max_rows)
        except TypeError:
            return launch_async(query)
    raise RuntimeError("TAP client exposes neither launch_job nor launch_job_async")


def _build_gaia_cone_adql(
    *,
    table_name: str,
    center_ra_deg: float,
    center_dec_deg: float,
    radius_deg: float,
    mag_limit: float | None,
    max_rows: int,
) -> str:
    mag_clause = ""
    if mag_limit is not None:
        mag_clause = f"AND phot_g_mean_mag <= {float(mag_limit):.6f}"
    # max_rows remains a transport-level MAXREC compatibility setting; it must
    # never silently change the ADQL projection or add a TOP row limit.
    return f"""
        SELECT
            source_id,
            ra,
            dec,
            phot_g_mean_mag
        FROM {table_name}
        WHERE 1 = CONTAINS(
            POINT('ICRS', ra, dec),
            CIRCLE('ICRS', {center_ra_deg:.10f}, {center_dec_deg:.10f}, {radius_deg:.10f})
        )
        {mag_clause}
    """


def _gaia_row_to_catalog_source(row, *, catalog_name: str) -> dict:
    source_id = str(row["source_id"])
    g = _to_float(_row_get(row, "phot_g_mean_mag"))
    ref_mags = {"G": g} if g is not None else {}
    return {
        "catalog_name": catalog_name,
        "source_id": source_id,
        "source_uid": make_catalog_source_uid(catalog_name, source_id),
        "ra_deg": float(row["ra"]),
        "dec_deg": float(row["dec"]),
        "epoch": 2016.0,
        "pmra_masyr": None,
        "pmdec_masyr": None,
        "ref_mags": ref_mags,
        "colors": {},
        "source_flags": {},
        "raw_json": {},
    }


def promote_selected_gaia_sources(
    session: Session,
    working_catalog: GaiaWorkingCatalog,
    source_ids: Iterable[str | int],
    *,
    diagnostics_out: dict[str, int] | None = None,
) -> dict[str, int]:
    """Persist only selected working-catalog rows in the canonical Gaia namespace.

    Existing canonical and per-field legacy links are inspected for this exact
    source-ID selection before any upsert or link is staged.  An unambiguous
    legacy object association is reused without changing the Object or removing
    historical links.  This helper deliberately leaves transaction commit to its caller.
    """

    if not isinstance(working_catalog, GaiaWorkingCatalog):
        raise TypeError("working_catalog must be a GaiaWorkingCatalog")
    catalog_source_ids = working_catalog.source_ids  # Also rejects a closed catalog.
    selected_ids = _normalise_selected_gaia_source_ids(source_ids)
    if diagnostics_out is not None:
        diagnostics_out.update({"promoted_new": 0, "promoted_existing": 0})
    if not selected_ids:
        return {}

    selected_set = set(selected_ids)
    positions: dict[str, int] = {}
    for index, source_id_value in enumerate(catalog_source_ids):
        source_id = str(source_id_value)
        if source_id in selected_set:
            positions[source_id] = index
    missing_ids = selected_set.difference(positions)
    if missing_ids:
        missing = ", ".join(sorted(missing_ids, key=lambda value: (int(value), value)))
        raise ValueError(f"selected Gaia source IDs are absent from the working catalog: {missing}")

    ra_values = working_catalog.ra_deg
    dec_values = working_catalog.dec_deg
    g_values = working_catalog.g_mag
    rows = [
        _gaia_row_to_catalog_source(
            _TapCsvRow(
                source_id=source_id,
                ra=float(ra_values[positions[source_id]]),
                dec=float(dec_values[positions[source_id]]),
                phot_g_mean_mag=float(g_values[positions[source_id]]),
            ),
            catalog_name="gaia_dr3",
        )
        for source_id in selected_ids
    ]

    legacy_catalog = CatalogSource.catalog_name.startswith(
        "auto_catalog_field_", autoescape=True
    )
    existing_stmt = (
        select(
            CatalogSource.catalog_name,
            CatalogSource.source_id,
            CatalogSource.catalog_source_id,
            ObjectCatalogLink.object_id,
        )
        .outerjoin(
            ObjectCatalogLink,
            ObjectCatalogLink.catalog_source_id == CatalogSource.catalog_source_id,
        )
        .where(
            CatalogSource.source_id.in_(selected_ids),
            or_(CatalogSource.catalog_name == "gaia_dr3", legacy_catalog),
        )
    )
    with session.no_autoflush:
        existing_rows = session.execute(existing_stmt).all()

    canonical_source_ids: set[str] = set()
    canonical_objects: dict[str, set[int]] = {}
    legacy_objects: dict[str, set[int]] = {}
    legacy_names: dict[str, set[str]] = {}
    for catalog_name_value, source_id_value, _catalog_source_id, object_id_value in existing_rows:
        source_id = str(source_id_value)
        catalog_name = str(catalog_name_value)
        if catalog_name == "gaia_dr3":
            canonical_source_ids.add(source_id)
        if object_id_value is None:
            continue
        object_id = int(object_id_value)
        if catalog_name == "gaia_dr3":
            canonical_objects.setdefault(source_id, set()).add(object_id)
        elif catalog_name.startswith("auto_catalog_field_"):
            legacy_objects.setdefault(source_id, set()).add(object_id)
            legacy_names.setdefault(source_id, set()).add(catalog_name)

    conflicts = []
    for source_id in selected_ids:
        canonical = canonical_objects.get(source_id, set())
        legacy = legacy_objects.get(source_id, set())
        if len(canonical) > 1 or len(legacy) > 1 or (canonical and legacy and canonical != legacy):
            conflicts.append(source_id)
    if conflicts:
        raise RuntimeError(
            "conflicting canonical/legacy Gaia object links for source IDs: "
            + ", ".join(conflicts)
        )

    if diagnostics_out is not None:
        diagnostics_out.update(
            {
                "promoted_new": len(selected_set.difference(canonical_source_ids)),
                "promoted_existing": len(selected_set.intersection(canonical_source_ids)),
            }
        )

    source_id_map = _upsert_selected_gaia_catalog_sources(session, rows)
    if set(source_id_map) != selected_set:
        raise RuntimeError("canonical Gaia upsert did not return every selected source ID")

    for source_id in selected_ids:
        legacy = legacy_objects.get(source_id, set())
        if legacy and not canonical_objects.get(source_id):
            session.add(
                ObjectCatalogLink(
                    object_id=next(iter(legacy)),
                    catalog_source_id=source_id_map[source_id],
                    association_method="LEGACY_GAIA_SOURCE_ID",
                    separation_arcsec=None,
                    comparison_epoch=None,
                    is_primary=False,
                    evidence={
                        "match": "exact_gaia_source_id",
                        "legacy_catalog_names": sorted(legacy_names[source_id]),
                    },
                )
            )
    return source_id_map


def _normalise_selected_gaia_source_ids(source_ids: Iterable[str | int]) -> list[str]:
    if isinstance(source_ids, (str, int, np.integer)) and not isinstance(
        source_ids, (bool, np.bool_)
    ):
        values = [source_ids]
    elif isinstance(source_ids, (bool, np.bool_)):
        raise TypeError("selected Gaia source IDs must be decimal strings or integers")
    else:
        try:
            values = list(source_ids)
        except TypeError:
            raise TypeError("selected Gaia source IDs must be iterable") from None

    normalized: set[str] = set()
    for value in values:
        if isinstance(value, (bool, np.bool_)):
            raise TypeError("selected Gaia source IDs must be decimal strings or integers")
        if isinstance(value, (int, np.integer)):
            source_id = str(int(value))
        elif isinstance(value, str):
            source_id = value
        else:
            raise TypeError("selected Gaia source IDs must be decimal strings or integers")
        if re.fullmatch(r"[0-9]+", source_id) is None:
            raise ValueError("selected Gaia source IDs must contain decimal digits only")
        normalized.add(source_id)
    return sorted(normalized, key=lambda value: (int(value), value))


def _upsert_selected_gaia_catalog_sources(
    session: Session, rows: list[dict]
) -> dict[str, int]:
    """Insert selected Gaia rows and minimally refresh known DR3 fields.

    Conflicts update only G photometry and epoch-2016 positions. In particular,
    proper motion, other photometry/colors, source metadata, and object links are
    not replaced by the deliberately compact working-catalog payload.
    """

    table = CatalogSource.__table__
    source_id_map: dict[str, int] = {}
    for start in range(0, len(rows), 1000):
        chunk = rows[start : start + 1000]
        stmt = insert(table).values(chunk)
        stmt = stmt.on_conflict_do_update(
            constraint="uq_catalog_sources_catalog_source",
            set_={
                "ra_deg": case(
                    (table.c.epoch == 2016.0, stmt.excluded.ra_deg),
                    else_=table.c.ra_deg,
                ),
                "dec_deg": case(
                    (table.c.epoch == 2016.0, stmt.excluded.dec_deg),
                    else_=table.c.dec_deg,
                ),
                "ref_mags": func.coalesce(
                    table.c.ref_mags, literal({}, type_=JSONB)
                ).op("||")(stmt.excluded.ref_mags),
            },
        ).returning(table.c.source_id, table.c.catalog_source_id)
        for returned_row in session.execute(stmt).all():
            source_id_map[str(returned_row[0])] = int(returned_row[1])
    return source_id_map


def _upsert_catalog_sources(session: Session, rows: list[dict]) -> None:
    if not rows:
        return
    table = CatalogSource.__table__
    chunk_size = 1000
    for start in range(0, len(rows), chunk_size):
        chunk = rows[start : start + chunk_size]
        stmt = insert(table).values(chunk)
        stmt = stmt.on_conflict_do_update(
            constraint="uq_catalog_sources_catalog_source",
            set_={
                "source_uid": stmt.excluded.source_uid,
                "ra_deg": stmt.excluded.ra_deg,
                "dec_deg": stmt.excluded.dec_deg,
                "epoch": stmt.excluded.epoch,
                "pmra_masyr": stmt.excluded.pmra_masyr,
                "pmdec_masyr": stmt.excluded.pmdec_masyr,
                "ref_mags": stmt.excluded.ref_mags,
                "colors": stmt.excluded.colors,
                "source_flags": stmt.excluded.source_flags,
                "raw_json": stmt.excluded.raw_json,
            },
        )
        session.execute(stmt)


def _select_frames(
    session: Session,
    *,
    frame_ids: list[int] | None,
    instrument: str | None,
    instrument_unit_id: int | None,
    only_wcs_ok: bool,
    limit: int | None,
) -> list[Frame]:
    stmt = select(Frame).options(selectinload(Frame.instrument_unit)).order_by(Frame.frame_id)
    if frame_ids is not None:
        stmt = stmt.where(Frame.frame_id.in_(frame_ids))
    if instrument:
        stmt = stmt.where(Frame.instrument == instrument)
    if instrument_unit_id is not None:
        stmt = stmt.where(Frame.instrument_unit_id == instrument_unit_id)
    if only_wcs_ok:
        stmt = stmt.where(Frame.wcs_status == "HEADER_WCS_OK")
    if limit is not None:
        stmt = stmt.limit(limit)
    return list(session.scalars(stmt).all())


def _to_float(value) -> float | None:
    if value is None:
        return None
    try:
        # astropy masked constants can fail on float but expose mask.
        if getattr(value, "mask", False):
            return None
    except Exception:
        pass
    try:
        x = float(value)
    except Exception:
        return None
    if math.isnan(x) or math.isinf(x):
        return None
    return x


def _jsonable(value):
    try:
        if getattr(value, "mask", False):
            return None
    except Exception:
        pass
    if value is None:
        return None
    if hasattr(value, "item"):
        try:
            return value.item()
        except Exception:
            pass
    if isinstance(value, (str, int, float, bool)):
        return value
    return str(value)


def _row_get(row, name: str):
    try:
        if name in row.colnames:
            return row[name]
    except Exception:
        pass
    return None
