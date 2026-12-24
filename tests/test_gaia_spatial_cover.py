"""Local numerical certificates and fake-TAP regressions for the working catalog."""

import asyncio
import json
import math
import re
from collections import Counter
from itertools import pairwise
from types import SimpleNamespace

import pytest

from grandgousier.catalogs import gaia_query as gq
from grandgousier.catalogs.gaia_uws import TapJobError, parse_error_document

_RECORDED_CONE = (327.527845854, 72.1834570114, 1.5210834563077151)
_RECORDED_CAP = (327.5856925568569, 72.15257069752039, 1.5593275240973905)


def _synthetic_rv_cones(count):
    # Only one real frame triple is available; all R/V inputs here are generated.
    ra, dec, _ = _RECORDED_CAP
    cones = []
    for i in range(count):
        sign = -1 if i % 2 == 0 else 1
        phase = math.tau * i / count
        cones.append((
            ra + sign * 0.08 + 0.012 * math.cos(phase),
            dec + sign * 0.021 + 0.008 * math.sin(phase),
            1.509 + 0.006 * (i % 13) / 12,
        ))
    return cones


def _distance_deg(ra1, dec1, ra2, dec2):
    # Independent unit-vector chord calculation (production uses angular atan2).
    def xyz(ra, dec):
        if abs(dec) == 90.0:
            return (0.0, 0.0, math.copysign(1.0, dec))
        a, d = math.radians(ra % 360), math.radians(dec)
        return (math.cos(d) * math.cos(a), math.cos(d) * math.sin(a), math.sin(d))

    chord = math.dist(xyz(ra1, dec1), xyz(ra2, dec2))
    return math.degrees(2.0 * math.asin(min(1.0, chord / 2.0)))


def _verify_cover(cones, caps, limit):
    assert all(0.0 <= ra < 360.0 and -90.0 <= dec <= 90.0 for ra, dec, _ in caps)
    assert all(0.0 < radius <= limit for _, _, radius in caps)
    for ra, dec, radius in cones:
        assert any(
            _distance_deg(ra, dec, cap_ra, cap_dec) + radius <= cap_radius + 5e-13
            for cap_ra, cap_dec, cap_radius in caps
        )


def _row(source_id, ra, dec, mag=None):
    return {"source_id": str(source_id), "ra": ra, "dec": dec, "phot_g_mean_mag": mag}


def _job(rows=(), status="OK", *, complete=True):
    return gq._StaticTapJob(gq._TapResponse(list(rows), "votable", complete, status))


class _FakeTap:
    def __init__(self, respond):
        self.respond = respond
        self.calls = []

    async def launch_job_async(self, query, *, maxrec, dump_to_file, output_format):
        assert dump_to_file is False
        assert output_format == "votable"
        self.calls.append((query, maxrec))
        response = self.respond(query, maxrec)
        if isinstance(response, BaseException):
            raise response
        return response


def _scripted(*replies):
    replies = iter(replies)
    return _FakeTap(lambda *_: next(replies))


def _fetch(cones, tap, *, radius_limit=1.6, **limits):
    return gq.fetch_gaia_working_catalog(
        cones,
        max_radius_deg=radius_limit,
        providers=[gq._GaiaTapProvider("synthetic", tap)],
        require_complete_coverage=True,
        **limits,
    )


def _query_geometry(query):
    assert query.count("CONTAINS(") == 1
    assert " OR " not in query
    assert not re.search(r"\bra\s*[<>]", query)
    circle = re.search(r"CIRCLE\('ICRS', ([^,]+), ([^,]+), ([^)]+)\)", query)
    assert circle is not None
    lower = re.search(r"\bdec >= (\S+)", query)
    upper = re.search(r"\bdec < (\S+)", query)
    return (
        tuple(map(float, circle.groups())),
        float(lower[1]) if lower else None,
        float(upper[1]) if upper else None,
    )


def _query_rows(query, rows):
    (ra, dec, radius), lower, upper = _query_geometry(query)
    return [
        row for row in rows
        if (lower is None or lower <= row["dec"])
        and (upper is None or row["dec"] < upper)
        and _distance_deg(ra, dec, row["ra"], row["dec"]) <= radius + 5e-13
    ]


@pytest.mark.parametrize("count", [20, 200, 1000])
def test_synthetic_rv_field_uses_one_bounded_adql_query(count):
    cones = _synthetic_rv_cones(count)
    plan = gq.plan_gaia_working_catalog_coverage(iter(cones), max_radius_deg=1.6)
    assert len(plan["covering_cones"]) == 1
    _verify_cover(cones, plan["covering_cones"], 1.6)

    source_id = "6917529027641081856"
    tap = _scripted(_job([_row(source_id, *_RECORDED_CAP[:2])]))
    catalog, diagnostics = asyncio.run(_fetch(cones, tap))
    with catalog:
        assert catalog.source_ids.tolist() == [source_id]
        assert math.isnan(catalog.g_mag[0])
    assert diagnostics["coverage_complete"] is True
    assert diagnostics["logical_queries"] == diagnostics["physical_parts"] == 1
    assert diagnostics["provider_attempts"] == len(tap.calls) == 1
    assert diagnostics["raw_cones"] == diagnostics["unique_footprints"] == count
    assert json.loads(json.dumps(diagnostics, allow_nan=False))["coverage_plan"] == plan
    query, maxrec = tap.calls[0]
    assert maxrec == gq.GAIA_WORKING_CATALOG_DEFAULT_MAXREC == 200_000
    assert len(query.encode("ascii")) <= 210
    assert query.startswith("SELECT source_id, ra, dec, phot_g_mean_mag\n")
    assert "phot_g_mean_mag <=" not in query and "TOP " not in query
    cap, lower, upper = _query_geometry(query)
    assert lower is upper is None
    assert list(cap) == plan["covering_cones"][0]
    _verify_cover(cones, [cap], 1.6)


def test_recorded_cone_is_inside_recorded_cap_without_claiming_full_field_reconstruction():
    _verify_cover([_RECORDED_CONE], [_RECORDED_CAP], 1.6)
    plan = gq.plan_gaia_working_catalog_coverage([_RECORDED_CONE], max_radius_deg=1.6)
    assert plan["covering_cones"] == [list(_RECORDED_CONE)]


@pytest.mark.parametrize(
    ("cones", "cap_count"),
    [
        ([(359.95, 7.2, 0.12), (0.03, 7.18, 0.15), (-0.1, 7.2, 0.07)], 1),
        ([(25.0, 89.89, 0.05), (220.0, 89.9, 0.12), (340.0, 89.91, 0.03)], 1),
        ([(25.0, -89.89, 0.05), (220.0, -89.9, 0.12), (340.0, -89.91, 0.03)], 1),
        ([(1.0, 90.0, 0.30), (359.0, 90.0, 0.1), (27.0, 90.0, 0.12)], 1),
        ([(12.3, -3.0, 0.30), (12.3, -3.0, 0.1)], 1),
        ([(0.0, 0.0, 0.2), (0.2, 0.0, 0.2)], 2),
    ],
    ids=["wrap", "north", "south", "coincident-pole", "coincident-radius-cap", "guarded-cap"],
)
def test_cover_geometry_is_provable_and_stable_under_input_order(cones, cap_count):
    limit = 0.30
    plan = gq.plan_gaia_working_catalog_coverage(cones, max_radius_deg=limit)
    assert plan == gq.plan_gaia_working_catalog_coverage(reversed(cones), max_radius_deg=limit)
    assert len(plan["covering_cones"]) == cap_count
    _verify_cover(cones, plan["covering_cones"], limit)


@pytest.mark.parametrize(
    ("cones", "message"),
    [
        ([(10.0, 20.0, 0.10000001)], "individual Gaia cone exceeds"),
        ([(0.0, 0.0, 0.01), (180.0, 0.0, 0.01)], "geometry is indeterminate"),
        ([(2.0 * i, 20.0, 0.05) for i in range(9)], "bounded cover plan"),
    ],
    ids=["over-radius", "undefined-centroid", "too-many-cover-groups"],
)
def test_unprovable_coverage_fails_before_tap(cones, message):
    tap = _scripted()
    with pytest.raises(ValueError, match=message):
        asyncio.run(_fetch(cones, tap, radius_limit=0.1))
    assert not tap.calls


def test_bounded_cover_groups_fetch_each_cap_and_deduplicate_the_overlap():
    cones = [(15.0, 0.0, 0.52), (15.85, 0.0, 0.52)]
    sources = [_row(1, 15.0, 0.0), _row(2, 15.43, 0.0), _row(3, 15.85, 0.0)]
    tap = _FakeTap(lambda query, _: _job(_query_rows(query, sources)))
    catalog, diagnostics = asyncio.run(_fetch(cones, tap, radius_limit=0.6, maxrec=2))
    with catalog:
        assert catalog.source_ids.tolist() == ["1", "2", "3"]
    assert diagnostics["logical_queries"] == 1
    assert diagnostics["physical_parts"] == diagnostics["provider_attempts"] == 2
    assert diagnostics["overflow_splits"] == 0
    assert diagnostics["rows_received"] == 4
    caps = [_query_geometry(query)[0] for query, _ in tap.calls]
    assert [list(cap) for cap in caps] == diagnostics["coverage_plan"]["covering_cones"]
    _verify_cover(cones, caps, 0.6)


@pytest.mark.parametrize(
    "cone",
    [_RECORDED_CAP, (359.96, -0.1, 0.25), (30.0, 89.85, 0.35), (30.0, -89.85, 0.35)],
    ids=["recorded-cap-with-synthetic-rows", "ra-seam", "north-pole", "south-pole"],
)
def test_overflow_recovers_the_exact_cap_without_gaps_or_duplicate_leaf_rows(cone):
    ra, dec, radius = cone
    edge_low, edge_high = max(-90.0, dec - radius), min(90.0, dec + radius)
    mid = edge_low + (edge_high - edge_low) / 2.0
    first_q = edge_low + (mid - edge_low) / 2.0
    third_q = mid + (edge_high - mid) / 2.0
    cuts = [edge_low, first_q, mid, third_q, edge_high]
    sources = []
    for lower, upper in pairwise(cuts):
        start_ra = 275.0 if abs(lower) == 90.0 else ra
        sources.append(_row(len(sources) + 1, start_ra, lower))
        middle_ra = 0.0 if ra > 359.0 else ra
        sources.append(_row(len(sources) + 1, middle_ra, (lower + upper) / 2.0))
    sources[-1] = _row(8, 271.0 if edge_high == 90.0 else ra, edge_high)
    # This is not a fixture belonging to the cap.
    sources.append(_row(99, ra + 180.0, 0.0))
    delivered = []

    def respond(query, maxrec):
        matched = _query_rows(query, sources)
        if len(matched) > maxrec:
            return _job(matched[:maxrec], "OVERFLOW", complete=False)
        delivered.extend(row["source_id"] for row in matched)
        return _job(matched)

    tap = _FakeTap(respond)
    catalog, diagnostics = asyncio.run(_fetch([cone], tap, maxrec=2))
    with catalog:
        assert catalog.source_ids.tolist() == [str(i) for i in range(1, 9)]
    assert Counter(delivered) == Counter(str(i) for i in range(1, 9))
    assert diagnostics["rows_received"] == 8
    assert diagnostics["physical_parts"] == diagnostics["provider_attempts"] == len(tap.calls) == 7
    assert diagnostics["overflow_splits"] == 3
    assert diagnostics["statement_timeout_splits"] == 0
    assert diagnostics["coverage_complete"] is True
    assert len({query for query, _ in tap.calls}) == 7
    parts = [_query_geometry(query) for query, _ in tap.calls]
    bands = [(lower, upper) for _, lower, upper in parts]
    assert bands == [
        (None, None),
        (None, mid), (None, first_q), (first_q, mid),
        (mid, None), (mid, third_q), (third_q, None),
    ]


def test_only_structured_statement_timeout_splits_and_preserves_failure_record():
    message = "canceling statement due to statement timeout"
    timeout = TapJobError(
        stage="phase",
        phase="ERROR",
        category="server_error",
        server_detail=parse_error_document(message.encode("ascii")),
        executionduration=30,
    )
    tap = _scripted(timeout, _job(), _job())
    catalog, diagnostics = asyncio.run(_fetch([_RECORDED_CONE], tap))
    with catalog:
        assert len(catalog) == 0
    assert diagnostics["coverage_complete"] is True
    assert diagnostics["statement_timeout_splits"] == 1
    assert diagnostics["overflow_splits"] == 0
    assert diagnostics["physical_parts"] == diagnostics["provider_attempts"] == 3
    failure, = diagnostics["provider_failures"]
    assert failure["provider"] == "synthetic"
    assert failure["category"] == "statement_timeout"
    assert failure["server_message"] == message
    assert _query_geometry(tap.calls[1][0])[2] == _query_geometry(tap.calls[2][0])[1]


def _track_rows_without_materialization(monkeypatch):
    maps = []
    original = gq._merge_working_catalog_rows

    def track(rows_by_id, rows):
        maps.append(rows_by_id)
        original(rows_by_id, rows)

    def unexpected(*args, **kwargs):
        pytest.fail("a partial catalog was materialized")

    monkeypatch.setattr(gq, "_merge_working_catalog_rows", track)
    monkeypatch.setattr(gq.GaiaWorkingCatalog, "_from_unique_rows", unexpected)
    return maps


class _MalformedResult:
    query_status = "OK"

    async def get_results(self):
        return gq._parse_tap_response(
            b"<VOTABLE><RESOURCE>", content_type="application/x-votable+xml", encoding="utf-8"
        )


@pytest.mark.parametrize(
    "last",
    [_job(status=None, complete=False), _MalformedResult(), _job([_row("invalid", 12.0, 0.1)])],
    ids=["incomplete", "result-parsing", "row-parsing"],
)
def test_failure_in_last_band_discards_rows_without_materializing_catalog(monkeypatch, last):
    seen = _track_rows_without_materialization(monkeypatch)
    tap = _scripted(_job(status="OVERFLOW", complete=False), _job([_row(7, 12.0, -0.1)]), last)
    with pytest.raises(gq.GaiaWorkingCatalogFetchError) as exc:
        asyncio.run(_fetch([(12.0, 0.0, 0.2)], tap))
    diagnostics = exc.value.diagnostics
    assert exc.value.__context__ is None
    assert diagnostics["physical_parts"] == diagnostics["provider_attempts"] == 3
    assert diagnostics["partial_rows_discarded"] is True
    assert diagnostics["coverage_complete"] is False
    assert diagnostics["unique_sources"] == 0
    assert seen and all(not rows for rows in seen)


@pytest.mark.parametrize(
    ("limits", "reason"),
    [
        ({"max_subdivision_depth": 1, "max_physical_parts": 5}, "max_subdivision_depth"),
        ({"max_subdivision_depth": 2, "max_physical_parts": 4}, "max_physical_parts"),
    ],
)
def test_split_budgets_stop_before_additional_queries_and_discard_partial_rows(
    monkeypatch, limits, reason
):
    seen = _track_rows_without_materialization(monkeypatch)
    overflow = _job(status="OVERFLOW", complete=False)
    tap = _scripted(overflow, _job([_row(123, 12.0, -0.1)]), overflow)
    with pytest.raises(gq.GaiaWorkingCatalogFetchError) as exc:
        asyncio.run(_fetch([(12.0, 0.0, 0.2)], tap, **limits))
    diagnostics = exc.value.diagnostics
    assert diagnostics["split_limit_reached"] == reason
    assert all(diagnostics[key] == value for key, value in limits.items())
    assert diagnostics["physical_parts"] == len(tap.calls) == 3
    assert diagnostics["rows_received"] == 1
    assert diagnostics["partial_rows_discarded"] is True
    assert diagnostics["coverage_complete"] is False
    assert seen == [{}]


def test_numerically_unprovable_split_never_retries_the_same_effective_geometry():
    tap = _scripted(_job(status="OVERFLOW", complete=False))
    with pytest.raises(gq.GaiaWorkingCatalogFetchError) as exc:
        asyncio.run(_fetch([(12.0, -30.0, 1e-13)], tap))
    assert len(tap.calls) == 1
    assert exc.value.diagnostics["split_limit_reached"] == "spatial_resolution"
    assert exc.value.diagnostics["overflow_splits"] == 0
    assert exc.value.diagnostics["coverage_complete"] is False


@pytest.mark.parametrize(
    ("category", "http_status"), [("read_timeout", None), ("http_error", 503)],
)
def test_transport_overflow_markers_allow_fallback_without_spending_another_part(
    category, http_status
):
    if http_status is None:
        error = gq.requests.exceptions.ReadTimeout("synthetic QUERY_STATUS=OVERFLOW")
    else:
        error = gq.requests.HTTPError("synthetic HTTP failure")
        error.response = SimpleNamespace(status_code=http_status)
        error.query_status = "OVERFLOW"
    first = _scripted(error)
    fallback = _scripted(_job([_row(1, 12.0, 0.0)]))
    catalog, diagnostics = asyncio.run(
        gq.fetch_gaia_working_catalog(
            [(12.0, 0.0, 0.2)],
            max_radius_deg=1.6,
            max_physical_parts=1,
            providers=[
                gq._GaiaTapProvider("first", first), gq._GaiaTapProvider("fallback", fallback),
            ],
            require_complete_coverage=True,
        )
    )
    with catalog:
        assert catalog.source_ids.tolist() == ["1"]
    assert len(first.calls) == len(fallback.calls) == 1
    assert first.calls == fallback.calls
    assert diagnostics["physical_parts"] == 1
    assert diagnostics["provider_attempts"] == 2
    assert diagnostics["providers_used"] == ["fallback"]
    assert diagnostics["coverage_complete"] is True
    assert diagnostics["overflow_events"] == []
    assert diagnostics["statement_timeout_splits"] == diagnostics["overflow_splits"] == 0
    failure, = diagnostics["provider_failures"]
    assert (failure["provider"], failure["category"], failure["http_status"]) == (
        "first", category, http_status,
    )
    assert "QUERY_STATUS" not in failure["error"]


def test_unstructured_timeouts_and_all_provider_failures_do_not_split(monkeypatch):
    seen = _track_rows_without_materialization(monkeypatch)
    first = _scripted(TimeoutError("canceling statement due to statement timeout"))
    second = _scripted(RuntimeError("provider refused"))
    with pytest.raises(gq.GaiaWorkingCatalogFetchError) as exc:
        asyncio.run(gq.fetch_gaia_working_catalog(
            [_RECORDED_CONE],
            max_radius_deg=1.6,
            providers=[gq._GaiaTapProvider("first", first), gq._GaiaTapProvider("second", second)],
            require_complete_coverage=True,
        ))
    diagnostics = exc.value.diagnostics
    assert first.calls == second.calls
    assert diagnostics["physical_parts"] == 1 and diagnostics["provider_attempts"] == 2
    assert diagnostics["statement_timeout_splits"] == diagnostics["overflow_splits"] == 0
    assert diagnostics["coverage_complete"] is False
    assert len(diagnostics["provider_failures"]) == 2
    assert not seen


def test_cancellation_stops_fetch_and_releases_rows_accumulated_in_previous_band(monkeypatch):
    seen = _track_rows_without_materialization(monkeypatch)

    async def cancel_while_waiting():
        started = asyncio.Event()
        cancelled = asyncio.Event()

        class WaitingResult:
            async def get_results(self):
                started.set()
                try:
                    await asyncio.Future()
                finally:
                    cancelled.set()

        tap = _scripted(
            _job(status="OVERFLOW", complete=False),
            _job([_row(123, 12.0, -0.1)]),
            WaitingResult(),
        )
        task = asyncio.create_task(_fetch([(12.0, 0.0, 0.2)], tap))
        await asyncio.wait_for(started.wait(), timeout=5)
        assert seen and "123" in seen[0]
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert cancelled.is_set()
        assert len(tap.calls) == 3

    asyncio.run(cancel_while_waiting())
    assert seen == [{}]
