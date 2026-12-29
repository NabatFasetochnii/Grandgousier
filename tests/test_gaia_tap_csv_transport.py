from __future__ import annotations

import asyncio
import base64
import dataclasses
import gzip
import io
import json
import re
import struct
import sys
from types import ModuleType

import numpy as np
import pytest
from astropy.table import MaskedColumn, Table

from grandgousier.catalogs import gaia_query as gq


class _FakeResponse:
    def __init__(
        self,
        body: bytes,
        *,
        content_type: str = "text/csv",
        status_code: int = 200,
        headers: dict[str, str] | None = None,
    ):
        self.content = body
        self.encoding = "utf-8"
        self.headers = headers or {"Content-Type": content_type}
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            raise gq.requests.HTTPError(f"HTTP {self.status_code}")


_CSV_SUCCESS = (
    b"source_id,ra,dec,phot_g_mean_mag\n"
    b"6917529027641081856,123.5,-22.25,15.1\n"
)
_VOTABLE_OK = b'''<?xml version="1.0" encoding="UTF-8"?>
<VOTABLE xmlns="http://www.ivoa.net/xml/VOTable/v1.3" version="1.3">
  <RESOURCE type="results">
    <INFO name="QUERY_STATUS" value="OK"/>
    <TABLE>
      <FIELD name="source_id" datatype="long"/>
      <FIELD name="ra" datatype="double"/>
      <FIELD name="dec" datatype="double"/>
      <FIELD name="phot_g_mean_mag" datatype="double"/>
      <DATA><TABLEDATA>
        <TR><TD>6917529027641081856</TD><TD>123.5</TD><TD>-22.25</TD><TD>15.1</TD></TR>
      </TABLEDATA></DATA>
    </TABLE>
    <INFO name="QUERY_STATUS" value="OK"/>
  </RESOURCE>
</VOTABLE>'''
_VOTABLE_BINARY_DATA = base64.b64encode(
    struct.pack(">qddd", 6917529027641081856, 123.5, -22.25, 15.1)
).decode("ascii")
_VOTABLE_BINARY = re.sub(
    rb"<DATA><TABLEDATA>.*?</TABLEDATA></DATA>",
    (
        "<DATA><BINARY><STREAM encoding='base64'>"
        f"{_VOTABLE_BINARY_DATA}</STREAM></BINARY></DATA>"
    ).encode("ascii"),
    _VOTABLE_OK,
    flags=re.DOTALL,
)
_VOTABLE_OVERFLOW = _VOTABLE_OK.replace(
    b'<INFO name="QUERY_STATUS" value="OK"/>',
    b'<INFO name="QUERY_STATUS" value="OVERFLOW">TAP row limit</INFO>',
    1,
)
_VOTABLE_MAXREC = _VOTABLE_OK.replace(
    b'<INFO name="QUERY_STATUS" value="OK"/>',
    b'<INFO name="QUERY_STATUS" value="MAXREC">TAP row limit</INFO>',
    1,
)


def _make_votable_result(
    rows,
    *,
    leading_status="OK",
    trailing_status=None,
    source_field_id="source_id",
    source_field_name="source_id",
):
    status_before_table = (
        f'<INFO name="QUERY_STATUS" value="{leading_status}"/>'
        if leading_status is not None
        else ""
    )
    status_after_table = (
        f'<INFO name="QUERY_STATUS" value="{trailing_status}">late {trailing_status}</INFO>'
        if trailing_status is not None
        else ""
    )
    table_rows = "".join(
        "<TR>"
        + "".join(f"<TD>{value}</TD>" for value in row)
        + "</TR>"
        for row in rows
    )
    return f"""<?xml version="1.0" encoding="UTF-8"?>
<VOTABLE xmlns="http://www.ivoa.net/xml/VOTable/v1.3" version="1.3">
  <RESOURCE type="results">
    {status_before_table}
    <TABLE>
      <FIELD ID="{source_field_id}" name="{source_field_name}" datatype="long"/>
      <FIELD ID="ra" name="ra" datatype="double"/>
      <FIELD ID="dec" name="dec" datatype="double"/>
      <FIELD ID="phot_g_mean_mag" name="phot_g_mean_mag" datatype="float"/>
      <DATA><TABLEDATA>{table_rows}</TABLEDATA></DATA>
    </TABLE>
    {status_after_table}
  </RESOURCE>
</VOTABLE>""".encode("utf-8")


class _AstroqueryResponse:
    def __init__(self, body, *, status=200, headers=None):
        self._body = body
        self.status = status
        self.reason = "OK" if status == 200 else "See Other"
        self._headers = list((headers or {}).items())

    def read(self, *_args, **_kwargs):
        return self._body

    def getheaders(self):
        return self._headers

    def getheader(self, name, default=None):
        wanted = name.casefold()
        return next(
            (value for key, value in self._headers if key.casefold() == wanted),
            default,
        )


class _AstroqueryTransport:
    def __init__(self, bodies):
        self.bodies = list(bodies)
        self.requests = []
        self.job_number = 0

    def connection(self, host, port, timeout=None):
        return _AstroqueryConnection(self, host, port, timeout)


class _AstroqueryConnection:
    def __init__(self, transport, host, port, timeout):
        self.transport = transport
        self.host = host
        self.port = port
        self.timeout = timeout
        self.method = None
        self.path = None

    def request(self, method, path, body=None, headers=None):
        self.method = method
        self.path = path
        self.transport.requests.append(
            {"method": method, "path": path, "timeout": self.timeout}
        )

    def getresponse(self):
        if self.method == "POST":
            self.transport.job_number += 1
            return _AstroqueryResponse(
                b"",
                status=303,
                headers={
                    "Location": (
                        f"https://example.invalid/tap/async/job-{self.transport.job_number}"
                    )
                },
            )
        if self.path.endswith("/phase"):
            return _AstroqueryResponse(b"COMPLETED")
        if self.path.endswith("/results/result"):
            if not self.transport.bodies:
                raise AssertionError("unexpected extra result request")
            return _AstroqueryResponse(
                self.transport.bodies.pop(0),
                headers={"Content-Type": "application/x-votable+xml"},
            )
        raise AssertionError((self.method, self.path))

    def close(self):
        return None


def _real_astroquery_client(monkeypatch, transport, *, timeout_sec=5.0):
    astroquery_tap = pytest.importorskip("astroquery.utils.tap.core")
    monkeypatch.setattr(gq.http.client, "HTTPConnection", transport.connection)
    monkeypatch.setattr(gq.http.client, "HTTPSConnection", transport.connection)
    return gq._build_bounded_astroquery_client(
        astroquery_tap.TapPlus,
        url="https://example.invalid/tap",
        timeout_sec=timeout_sec,
    )


def _fake_post(monkeypatch, response_or_responses, seen=None):
    responses = list(response_or_responses) if isinstance(response_or_responses, list) else [response_or_responses]

    def fake_post(url, *, data, headers, timeout):
        if seen is not None:
            seen.append({"url": url, "data": data, "headers": headers, "timeout": timeout})
        if not responses:
            raise AssertionError("unexpected extra HTTP attempt")
        return responses.pop(0)

    monkeypatch.setattr(gq.requests, "post", fake_post)


def test_tap_csv_keeps_gaia_source_id_as_exact_text_and_sniffs_body(monkeypatch):
    seen = []
    _fake_post(monkeypatch, _FakeResponse(_CSV_SUCCESS, content_type="text/plain"), seen)
    client = gq._HttpCsvTapClient("https://example.invalid/tap", timeout_sec=17)
    job = client.launch_job("SELECT * FROM gaiadr3.gaia_source", maxrec=10)
    rows = job.get_results()

    assert seen[0]["url"] == "https://example.invalid/tap/sync"
    assert seen[0]["data"]["FORMAT"] == "csv"
    assert seen[0]["data"]["MAXREC"] == "10"
    assert seen[0]["headers"]["Accept"].startswith("text/csv")
    assert seen[0]["timeout"] == 17.0
    assert rows[0]["source_id"] == "6917529027641081856"
    assert rows[0]["ra"] == 123.5
    assert job.response.format == "csv"
    assert job.response.complete is True


def test_aip_votable_ok_keeps_64_bit_source_id_as_text(monkeypatch):
    _fake_post(monkeypatch, _FakeResponse(_VOTABLE_OK, content_type="text/plain"))
    job = gq._HttpCsvTapClient("https://example.invalid/tap").launch_job("SELECT ...")

    rows = job.get_results()
    assert job.response.format == "votable"
    assert job.response.query_status == "OK"
    assert job.response.complete is True
    assert rows[0]["source_id"] == "6917529027641081856"
    assert rows[0]["ra"] == 123.5


def test_votable_binary_keeps_64_bit_source_id_as_text():
    response = gq._parse_tap_response(
        _VOTABLE_BINARY,
        content_type="application/x-votable+xml",
        encoding="utf-8",
    )

    assert response.complete is True
    assert response.rows[0]["source_id"] == "6917529027641081856"


def test_votable_query_status_error_is_informative_without_body_or_secret(monkeypatch):
    body = b'''<?xml version="1.0"?>
    <VOTABLE><RESOURCE><INFO name="QUERY_STATUS" value="ERROR">
      Invalid ADQL near source_id; token=do-not-leak; authorization=Bearer also-do-not-leak
    </INFO></RESOURCE><SECRET>full-body-marker</SECRET></VOTABLE>'''
    _fake_post(monkeypatch, _FakeResponse(body, content_type="application/x-votable+xml"))

    with pytest.raises(gq._TapQueryStatusError) as excinfo:
        gq._HttpCsvTapClient("https://example.invalid/tap").launch_job("SELECT ...")

    message = str(excinfo.value)
    assert "QUERY_STATUS=ERROR" in message
    assert "Invalid ADQL" in message
    assert "do-not-leak" not in message
    assert "also-do-not-leak" not in message
    assert "full-body-marker" not in message
    assert "<VOTABLE" not in message


@pytest.mark.parametrize("gzip_body", [False, True])
def test_query_status_scans_complete_results_resource_after_long_table(gzip_body):
    body = _make_votable_result(
        [
            (9007199254740993 + index, 12.0, -3.0, 18.0)
            for index in range(2048)
        ],
        trailing_status="OVERFLOW",
    )
    encoded = gzip.compress(body) if gzip_body else body

    if gzip_body:
        with gzip.GzipFile(fileobj=io.BytesIO(encoded), mode="rb") as stream:
            chunks = list(iter(lambda: stream.read(37), b""))
    else:
        chunks = (
            body[offset : offset + 37] for offset in range(0, len(body), 37)
        )

    assert gq._scan_tap_query_status(chunks) == "OVERFLOW"
    assert gq._extract_tap_query_status(encoded) == "OVERFLOW"


def test_query_status_is_scoped_to_results_resource_and_preserves_missing_unknown():
    body = _make_votable_result(
        [(9007199254740993, 12.0, -3.0, 18.0)],
        trailing_status="OVERFLOW",
    ).replace(
        b'<RESOURCE type="results">',
        b'<RESOURCE type="metadata"><INFO name="QUERY_STATUS" value="ERROR"/></RESOURCE>'
        b'<RESOURCE type="results">',
        1,
    )
    assert gq._extract_tap_query_status(body) == "OVERFLOW"

    missing = _make_votable_result(
        [(9007199254740993, 12.0, -3.0, 18.0)],
        leading_status=None,
    )
    assert gq._extract_tap_query_status(missing) is None

    unsupported = _make_votable_result(
        [(9007199254740993, 12.0, -3.0, 18.0)],
        leading_status="PAUSED",
    )
    assert gq._extract_tap_query_status(unsupported) == "PAUSED"


@pytest.mark.parametrize("gzip_body", [False, True])
def test_real_astroquery_fetch_trailing_overflow_splits_and_discards_partial_rows(
    monkeypatch, gzip_body
):
    bodies = [
        _make_votable_result(
            [(9007199254740993, 12.0, -3.0, 18.0)],
            trailing_status="OVERFLOW",
        ),
        _make_votable_result([(2, 12.0, -3.0, 18.0)]),
        _make_votable_result([(3, 12.0, -3.0, 18.0)]),
    ]
    if gzip_body:
        bodies = [gzip.compress(body) for body in bodies]
    transport = _AstroqueryTransport(bodies)
    client = _real_astroquery_client(monkeypatch, transport)

    catalog, diagnostics = asyncio.run(
        gq.fetch_gaia_working_catalog(
            [(12.0, -3.0, 0.5)],
            max_radius_deg=1.0,
            maxrec=100,
            providers=[_working_provider(client, "transport_stub")],
            require_complete_coverage=True,
        )
    )

    assert catalog.source_ids.tolist() == ["2", "3"]
    assert diagnostics["coverage_complete"] is True
    assert diagnostics["provider_attempts"] == 3
    assert diagnostics["rows_received"] == 2
    assert diagnostics["overflow_splits"] == 1
    assert diagnostics["overflow_events"][0]["query_status"] == "OVERFLOW"
    catalog.close()


@pytest.mark.parametrize("gzip_body", [False, True])
def test_real_astroquery_fetch_trailing_error_falls_back_without_partial_rows(
    monkeypatch, gzip_body
):
    error_body = _make_votable_result(
        [(9007199254740993, 12.0, -3.0, 18.0)],
        trailing_status="ERROR",
    )
    success_body = _make_votable_result([(2, 12.0, -3.0, 18.0)])
    if gzip_body:
        error_body = gzip.compress(error_body)
        success_body = gzip.compress(success_body)
    transport = _AstroqueryTransport([error_body, success_body])
    first = _real_astroquery_client(monkeypatch, transport)
    second = _real_astroquery_client(monkeypatch, transport)

    catalog, diagnostics = asyncio.run(
        gq.fetch_gaia_working_catalog(
            [(12.0, -3.0, 0.5)],
            max_radius_deg=1.0,
            providers=[
                _working_provider(first, "error_provider"),
                _working_provider(second, "success_provider"),
            ],
            require_complete_coverage=True,
        )
    )

    assert catalog.source_ids.tolist() == ["2"]
    assert diagnostics["coverage_complete"] is True
    assert diagnostics["provider_attempts"] == 2
    assert diagnostics["overflow_splits"] == 0
    assert diagnostics["provider_failures"][0]["provider"] == "error_provider"
    assert "9007199254740993" not in json.dumps(diagnostics)
    catalog.close()


def test_real_astroquery_factory_uses_names_over_ids_for_bounded_and_unbounded_timeout(
    monkeypatch,
):
    body = _make_votable_result(
        [(9007199254740993, 12.0, -3.0, 18.0)],
        source_field_id="datalinkID",
        source_field_name="source_id",
    )
    transport = _AstroqueryTransport([body, body])
    bounded = _real_astroquery_client(monkeypatch, transport, timeout_sec=5.0)
    unbounded = _real_astroquery_client(monkeypatch, transport, timeout_sec=None)

    for client in (bounded, unbounded):
        assert client.use_names_over_ids is True
        job = client.launch_job_async(
            "SELECT source_id, ra, dec, phot_g_mean_mag FROM gaiadr3.gaia_source",
            maxrec=10,
            dump_to_file=False,
            output_format="votable",
        )
        table = job.get_results()
        assert table.colnames == ["source_id", "ra", "dec", "phot_g_mean_mag"]
        assert int(table["source_id"][0]) == 9_007_199_254_740_993
        assert str(int(table["source_id"][0])) == "9007199254740993"
    assert [request["timeout"] for request in transport.requests] == [
        5.0,
        5.0,
        5.0,
        None,
        None,
        None,
    ]


def test_real_astroquery_fetch_uses_column_merge_and_preserves_row_parity(monkeypatch):
    body = _make_votable_result(
        [
            (10, 360.0, 1.0, 15.0),
            (10, -0.0, 1.0, 17.0),
            (2, 4.0, 0.0, 15.0),
            (2, 3.0, 0.0, 16.0),
            (9007199254740993, -1.0, -1.0, 18.0),
        ]
    )
    transport = _AstroqueryTransport([body])
    client = _real_astroquery_client(monkeypatch, transport)
    merge_calls = {"table": 0, "rows": 0}
    original_table_merge = gq._merge_working_catalog_table_rows
    original_row_merge = gq._merge_working_catalog_rows

    def spy_table_merge(*args, **kwargs):
        merge_calls["table"] += 1
        return original_table_merge(*args, **kwargs)

    def spy_row_merge(*args, **kwargs):
        merge_calls["rows"] += 1
        return original_row_merge(*args, **kwargs)

    monkeypatch.setattr(gq, "_merge_working_catalog_table_rows", spy_table_merge)
    monkeypatch.setattr(gq, "_merge_working_catalog_rows", spy_row_merge)
    catalog, diagnostics = asyncio.run(
        gq.fetch_gaia_working_catalog(
            [(12.0, -3.0, 0.5)],
            max_radius_deg=1.0,
            providers=[_working_provider(client)],
            require_complete_coverage=True,
        )
    )

    assert catalog.source_ids.tolist() == ["2", "10", "9007199254740993"]
    np.testing.assert_allclose(catalog.ra_deg, [3.0, 0.0, 359.0])
    np.testing.assert_allclose(catalog.dec_deg, [0.0, 1.0, -1.0])
    np.testing.assert_allclose(catalog.g_mag, [16.0, 15.0, 18.0])
    assert diagnostics["rows_received"] == 5
    assert merge_calls == {"table": 1, "rows": 0}
    catalog.close()


def test_votable_overflow_is_incomplete_and_provider_falls_back(monkeypatch):
    seen = []
    _fake_post(
        monkeypatch,
        [
            _FakeResponse(_VOTABLE_OVERFLOW, content_type="application/x-votable+xml"),
            _FakeResponse(_CSV_SUCCESS, content_type="text/csv"),
        ],
        seen,
    )
    providers = [
        gq._GaiaTapProvider("first", gq._HttpCsvTapClient("https://first.invalid/tap")),
        gq._GaiaTapProvider("second", gq._HttpCsvTapClient("https://second.invalid/tap")),
    ]

    rows, provider_name, failures = gq._query_gaia_cone(
        providers,
        center_ra_deg=10.0,
        center_dec_deg=20.0,
        radius_deg=0.25,
        mag_limit=19.0,
        max_rows=2000,
    )

    assert [attempt["url"] for attempt in seen] == [
        "https://first.invalid/tap/sync",
        "https://second.invalid/tap/sync",
    ]
    assert provider_name == "second"
    assert failures["first"].startswith("_TapIncompleteResponseError:")
    assert rows[0]["source_id"] == "6917529027641081856"


def test_votable_overflow_exposes_completeness_without_exposing_partial_rows():
    response = gq._parse_tap_response(
        _VOTABLE_OVERFLOW,
        content_type="application/x-votable+xml",
        encoding="utf-8",
    )

    assert response.format == "votable"
    assert response.query_status == "OVERFLOW"
    assert response.complete is False
    with pytest.raises(gq._TapIncompleteResponseError, match="incomplete"):
        gq._StaticTapJob(response).get_results()


def test_votable_maxrec_status_is_incomplete():
    response = gq._parse_tap_response(
        _VOTABLE_MAXREC,
        content_type="application/x-votable+xml",
        encoding="utf-8",
    )

    assert response.complete is False
    assert response.query_status == "MAXREC"


def test_csv_reaching_transport_cap_is_not_treated_as_complete(monkeypatch):
    _fake_post(monkeypatch, _FakeResponse(_CSV_SUCCESS, content_type="text/csv"))
    job = gq._HttpCsvTapClient("https://example.invalid/tap").launch_job(
        "SELECT ...", maxrec=1
    )

    assert job.response.complete is False
    assert job.response.query_status == "MAXREC_REACHED"
    with pytest.raises(gq._TapIncompleteResponseError, match="MAXREC_REACHED"):
        job.get_results()


@pytest.mark.parametrize(
    ("body", "content_type", "message"),
    [
        (b"<VOTABLE><RESOURCE>", "application/xml", "malformed"),
        (b"<?xml version='1.0'?><ProxyError>marker</ProxyError>", "text/plain", "not a VOTable"),
        (b"<!doctype html><html><body>proxy marker</body></html>", "text/html", "HTML"),
        (b"proxy error marker", "text/plain", "unknown or unsupported"),
    ],
)
def test_unknown_html_and_malformed_responses_are_rejected_without_body(
    monkeypatch, body, content_type, message
):
    _fake_post(monkeypatch, _FakeResponse(body, content_type=content_type))

    with pytest.raises(RuntimeError, match=re.escape(message)) as excinfo:
        gq._HttpCsvTapClient("https://example.invalid/tap").launch_job("SELECT ...")

    assert "marker" not in str(excinfo.value)
    assert "<" not in str(excinfo.value)


def test_http_proxy_error_does_not_publish_response_body(monkeypatch):
    _fake_post(
        monkeypatch,
        _FakeResponse(
            b"proxy-secret-body-marker",
            content_type="text/html",
            status_code=502,
        ),
    )

    with pytest.raises(RuntimeError, match="status 502") as excinfo:
        gq._HttpCsvTapClient("https://example.invalid/tap").launch_job("SELECT ...")

    assert "proxy-secret-body-marker" not in str(excinfo.value)


def test_provider_failure_summary_does_not_echo_arbitrary_exception_body():
    diagnostic = gq._format_provider_failure(RuntimeError("proxy-secret-body-marker"))

    assert diagnostic == "RuntimeError: provider request or response failed"
    assert "proxy-secret-body-marker" not in diagnostic


def test_gaia_adql_selects_only_minimal_columns_without_hidden_limit_or_ordering():
    adql = gq._build_gaia_cone_adql(
        table_name="gaiadr3.gaia_source",
        center_ra_deg=10.0,
        center_dec_deg=20.0,
        radius_deg=0.25,
        mag_limit=19.0,
        max_rows=17,
    )
    select = re.search(r"SELECT(.*?)FROM", adql, flags=re.IGNORECASE | re.DOTALL)
    assert select is not None
    assert [column.strip().casefold() for column in select.group(1).split(",")] == [
        "source_id",
        "ra",
        "dec",
        "phot_g_mean_mag",
    ]
    lowered = adql.casefold()
    for unwanted in (
        "top",
        "order by",
        "ref_epoch",
        "pmra",
        "pmdec",
        "ruwe",
        "duplicated_source",
        "phot_bp_mean_mag",
        "phot_rp_mean_mag",
    ):
        assert unwanted not in lowered


def test_gaia_row_conversion_persists_only_minimal_g_source_state():
    row = gq._TapCsvRow(
        source_id="6917529027641081856",
        ra=123.5,
        dec=-22.25,
        phot_g_mean_mag=15.1,
        ref_epoch=1991.25,
        pmra=12.0,
        pmdec=-4.0,
        phot_bp_mean_mag=15.4,
        phot_rp_mean_mag=14.8,
        ruwe=1.03,
        duplicated_source=True,
    )

    source = gq._gaia_row_to_catalog_source(row, catalog_name="gaia_dr3")

    assert source["source_id"] == "6917529027641081856"
    assert source["ra_deg"] == 123.5
    assert source["dec_deg"] == -22.25
    assert source["epoch"] == 2016.0
    assert source["pmra_masyr"] is None
    assert source["pmdec_masyr"] is None
    assert source["ref_mags"] == {"G": 15.1}
    assert source["colors"] == {}
    assert source["source_flags"] == {}
    assert source["raw_json"] == {}


def test_provider_chain_uses_http_mirrors_before_esac(monkeypatch):
    class _FakeGaia:
        pass

    astroquery_module = ModuleType("astroquery")
    astroquery_module.__path__ = []
    gaia_module = ModuleType("astroquery.gaia")
    gaia_module.Gaia = _FakeGaia()
    astroquery_module.gaia = gaia_module
    monkeypatch.setitem(sys.modules, "astroquery", astroquery_module)
    monkeypatch.setitem(sys.modules, "astroquery.gaia", gaia_module)

    providers = gq._build_gaia_tap_providers(23)
    assert providers[0].name == "gaia_aip_csv"
    assert isinstance(providers[0].client, gq._HttpCsvTapClient)
    assert providers[1].name == "gaia_ari_csv"
    assert isinstance(providers[1].client, gq._HttpCsvTapClient)
    assert providers[-1].name == "gaia_esac"


def test_working_provider_chain_uses_astroquery_tap_with_esac_first(monkeypatch):
    constructed = []

    class _FakeTapConn:
        def __init__(self, **kwargs):
            self.connection_handler = kwargs["connhandler"]

    class _FakeTapPlus:
        def __init__(self, *, url, connhandler, use_names_over_ids):
            constructed.append(
                {
                    "url": url,
                    "connhandler": connhandler,
                    "use_names_over_ids": use_names_over_ids,
                }
            )
            self.url = url
            self.connhandler = connhandler
            self.use_names_over_ids = use_names_over_ids

    astroquery_module = ModuleType("astroquery")
    astroquery_module.__path__ = []
    utils_module = ModuleType("astroquery.utils")
    utils_module.__path__ = []
    tap_module = ModuleType("astroquery.utils.tap")
    tap_module.__path__ = []
    core_module = ModuleType("astroquery.utils.tap.core")
    conn_package = ModuleType("astroquery.utils.tap.conn")
    conn_package.__path__ = []
    conn_module = ModuleType("astroquery.utils.tap.conn.tapconn")
    conn_module.TapConn = _FakeTapConn
    core_module.TapPlus = _FakeTapPlus
    astroquery_module.utils = utils_module
    utils_module.tap = tap_module
    tap_module.core = core_module
    tap_module.conn = conn_package
    conn_package.tapconn = conn_module
    monkeypatch.setitem(sys.modules, "astroquery", astroquery_module)
    monkeypatch.setitem(sys.modules, "astroquery.utils", utils_module)
    monkeypatch.setitem(sys.modules, "astroquery.utils.tap", tap_module)
    monkeypatch.setitem(sys.modules, "astroquery.utils.tap.core", core_module)
    monkeypatch.setitem(sys.modules, "astroquery.utils.tap.conn", conn_package)
    monkeypatch.setitem(sys.modules, "astroquery.utils.tap.conn.tapconn", conn_module)

    providers = gq._build_gaia_working_catalog_providers(23)

    assert [provider.name for provider in providers] == [
        "gaia_esac",
        "gaia_aip",
        "gaia_ari",
    ]
    assert [item["url"] for item in constructed] == [
        "https://gea.esac.esa.int/tap-server/tap",
        "https://gaia.aip.de/tap",
        "https://gaia.ari.uni-heidelberg.de/tap",
    ]
    assert [provider.client.url for provider in providers] == [
        item["url"] for item in constructed
    ]
    assert [item["use_names_over_ids"] for item in constructed] == [True, True, True]
    handlers = [
        item["connhandler"]._connection_handler.connection_handler
        for item in constructed
    ]
    assert [handler.timeout_sec for handler in handlers] == [23.0, 23.0, 23.0]
    connections = [handler.get_connection() for handler in handlers]
    try:
        assert [connection.timeout for connection in connections] == [23.0, 23.0, 23.0]
    finally:
        for connection in connections:
            connection.close()


def _working_row(source_id, ra, dec, g_mag):
    return gq._TapCsvRow(
        source_id=source_id,
        ra=ra,
        dec=dec,
        phot_g_mean_mag=g_mag,
    )


class _AsyncTapJob:
    def __init__(self, rows, *, query_status="OK", complete=True):
        self.response = gq._TapResponse(
            rows=list(rows),
            format="votable",
            complete=complete,
            query_status=query_status,
        )

    async def get_results(self):
        if not self.response.complete:
            raise gq._TapIncompleteResponseError(
                "TAP response is incomplete",
                query_status=self.response.query_status,
            )
        return self.response.rows


class _ScriptedAsyncTapClient:
    def __init__(self, steps):
        self.steps = list(steps)
        self.calls = []

    async def launch_job_async(self, query, *, maxrec, dump_to_file, output_format):
        self.calls.append(
            {
                "query": query,
                "maxrec": maxrec,
                "dump_to_file": dump_to_file,
                "output_format": output_format,
            }
        )
        if not self.steps:
            raise AssertionError("unexpected extra async TAP query")
        step = self.steps.pop(0)
        if isinstance(step, BaseException):
            raise step
        return step

    def launch_job(self, *args, **kwargs):
        raise AssertionError("new working-catalog API must use async TAP")

    def commit(self):
        raise AssertionError("working-catalog fetch must not commit")

    def execute(self, *args, **kwargs):
        raise AssertionError("working-catalog fetch must not execute SQL")


def _working_provider(client, name="fake"):
    return gq._GaiaTapProvider(name=name, client=client)


def test_gaia_working_catalog_is_compact_deduplicated_and_source_id_sorted():
    catalog = gq.GaiaWorkingCatalog(
        [
            _working_row("10", 20.0, -2.0, 15.0),
            _working_row("2", 30.0, 3.0, 14.0),
            _working_row("10", 19.0, -2.0, 15.0),
        ]
    )

    assert not dataclasses.is_dataclass(catalog)
    assert catalog.source_ids.dtype.kind == "U"
    assert catalog.source_ids.tolist() == ["2", "10"]
    assert catalog.ra_deg.tolist() == [30.0, 19.0]
    assert catalog.dec_deg.dtype == np.dtype(np.float64)
    assert catalog.g_mag.dtype == np.dtype(np.float64)
    assert not catalog.source_ids.flags.writeable
    assert not catalog.ra_deg.flags.writeable
    with pytest.raises(TypeError):
        json.dumps(catalog)


def test_gaia_working_catalog_table_input_matches_row_api_with_masks_and_duplicates():
    rows = [
        _working_row("10", 360.0, 1.0, np.nan),
        _working_row("10", -0.0, 1.0, 17.0),
        _working_row("2", 4.0, 0.0, 15.0),
        _working_row("2", 3.0, 0.0, 16.0),
        _working_row("9007199254740993", -1.0, -1.0, np.nan),
    ]
    table = Table(
        {
            "source_id": np.asarray([10, 10, 2, 2, 9_007_199_254_740_993], dtype=np.int64),
            "ra": np.asarray([360.0, -0.0, 4.0, 3.0, -1.0], dtype=np.float64),
            "dec": np.asarray([1.0, 1.0, 0.0, 0.0, -1.0], dtype=np.float64),
            "phot_g_mean_mag": MaskedColumn(
                [np.nan, 17.0, 15.0, 16.0, np.nan],
                mask=[True, False, False, False, False],
            ),
        },
        masked=True,
    )

    row_catalog = gq.GaiaWorkingCatalog(rows)
    table_catalog = gq.GaiaWorkingCatalog(table)

    np.testing.assert_array_equal(table_catalog.source_ids, row_catalog.source_ids)
    np.testing.assert_array_equal(table_catalog.ra_deg, row_catalog.ra_deg)
    np.testing.assert_array_equal(table_catalog.dec_deg, row_catalog.dec_deg)
    np.testing.assert_allclose(
        table_catalog.g_mag, row_catalog.g_mag, equal_nan=True
    )
    assert table_catalog.source_ids.tolist() == [
        "2",
        "10",
        "9007199254740993",
    ]
    assert table_catalog._source_id_to_index["9007199254740993"] == 2
    assert table_catalog.ra_deg.tolist() == [3.0, 0.0, 359.0]
    assert table_catalog.g_mag[:2].tolist() == [16.0, 17.0]
    assert np.isnan(table_catalog.g_mag[2])
    assert all(
        not array.flags.writeable
        for array in (
            table_catalog.source_ids,
            table_catalog.ra_deg,
            table_catalog.dec_deg,
            table_catalog.g_mag,
        )
    )

    with pytest.raises(ValueError, match="invalid Gaia position"):
        gq.GaiaWorkingCatalog(
            Table(
                {
                    "source_id": np.asarray([1], dtype=np.int64),
                    "ra": np.asarray([0.0]),
                    "dec": np.asarray([91.0]),
                    "phot_g_mean_mag": np.asarray([15.0]),
                }
            )
        )

    table_catalog.nearest_neighbor_separations(["2"])
    assert table_catalog._nearest_neighbor_catalog is not None
    assert table_catalog._nearest_neighbor_cache
    table_catalog.clear()
    assert len(table_catalog) == 0
    assert table_catalog._nearest_neighbor_catalog is None
    assert table_catalog._nearest_neighbor_cache == {}
    table_catalog.close()
    with pytest.raises(RuntimeError, match="closed"):
        _ = table_catalog.source_ids


def test_gaia_working_catalog_reuses_neighbor_results_until_clear(monkeypatch):
    catalog = gq.GaiaWorkingCatalog(
        [
            _working_row("1", 10.0, 0.0, 15.0),
            _working_row("2", 10.0 + 1.0 / 3600.0, 0.0, 16.0),
            _working_row("3", 20.0, 0.0, 17.0),
        ]
    )
    original_match = gq.SkyCoord.match_to_catalog_sky
    match_calls = 0

    def count_matches(self, *args, **kwargs):
        nonlocal match_calls
        match_calls += 1
        return original_match(self, *args, **kwargs)

    monkeypatch.setattr(gq.SkyCoord, "match_to_catalog_sky", count_matches)
    source_id_to_index = catalog._source_id_to_index

    first = catalog.nearest_neighbor_separations(["1", "2", "1", "missing"])
    second = catalog.nearest_neighbor_separations(["2", "1", "missing"])

    assert match_calls == 1
    assert second == first
    assert catalog._source_id_to_index is source_id_to_index
    third = catalog.nearest_neighbor_separations(["3"])
    assert match_calls == 2
    assert third["3"] is not None
    catalog.clear()
    assert catalog._nearest_neighbor_catalog is None
    assert catalog._nearest_neighbor_cache == {}
    assert catalog._source_id_to_index == {}
    assert catalog._source_id_to_index is not source_id_to_index
    catalog.close()
    assert catalog._source_id_to_index == {}


def test_gaia_working_catalog_nearest_match_is_radius_bounded_and_wrap_safe():
    catalog = gq.GaiaWorkingCatalog(
        [
            _working_row("1", 359.9, 0.0, 15.0),
            _working_row("2", 10.0, 0.0, 16.0),
        ]
    )

    indices, separations = catalog.match_nearest(
        np.array([0.1, 10.5]),
        np.array([0.0, 0.0]),
        radius_arcsec=1200.0,
    )

    assert indices.tolist() == [0, -1]
    assert separations[0] == pytest.approx(720.0, abs=1e-6)
    assert np.isinf(separations[1])
    with pytest.raises(ValueError, match="max_positions"):
        catalog.match_nearest([0.0, 1.0], [0.0, 0.0], radius_arcsec=1, max_positions=1)


def test_gaia_working_catalog_clear_and_context_manager_close_lifecycle():
    catalog = gq.GaiaWorkingCatalog([_working_row("1", 1.0, 2.0, 3.0)])
    catalog.clear()
    assert len(catalog) == 0
    assert catalog.source_ids.size == 0

    with gq.GaiaWorkingCatalog([_working_row("2", 4.0, 5.0, 6.0)]) as opened:
        assert len(opened) == 1

    with pytest.raises(RuntimeError, match="closed"):
        len(opened)
    with pytest.raises(RuntimeError, match="closed"):
        _ = opened.source_ids
    with pytest.raises(RuntimeError, match="closed"):
        opened.clear()


def test_fetch_gaia_working_catalog_is_read_only_json_safe_and_uses_async_tap(monkeypatch):
    def forbid_side_effect(*args, **kwargs):
        raise AssertionError("read-only Gaia working-catalog fetch attempted persistence")

    monkeypatch.setattr(gq.Session, "commit", forbid_side_effect)
    monkeypatch.setattr(gq.Session, "execute", forbid_side_effect)
    monkeypatch.setattr(gq, "_upsert_catalog_sources", forbid_side_effect)
    client = _ScriptedAsyncTapClient(
        [_AsyncTapJob([_working_row("6917529027641081856", 12.0, -3.0, 15.1)])]
    )
    catalog, diagnostics = asyncio.run(
        gq.fetch_gaia_working_catalog(
            [(12.0, -3.0, 0.5)],
            max_radius_deg=1.0,
            providers=[_working_provider(client)],
        )
    )

    assert catalog.source_ids.tolist() == ["6917529027641081856"]
    assert len(client.calls) == 1
    assert client.calls[0]["maxrec"] == 200_000
    assert client.calls[0]["dump_to_file"] is False
    assert client.calls[0]["output_format"] == "votable"
    assert "launch_job_async" in type(client).__dict__
    query = client.calls[0]["query"]
    select = re.search(r"SELECT\s+(.*?)\s+FROM", query, flags=re.IGNORECASE | re.DOTALL)
    assert select is not None
    assert [column.strip().casefold() for column in select.group(1).split(",")] == [
        "source_id",
        "ra",
        "dec",
        "phot_g_mean_mag",
    ]
    assert query.upper().count("CIRCLE(") == 1
    assert query.upper().count("CONTAINS(") == 1
    assert "TOP" not in query.upper()
    assert diagnostics["logical_queries"] == 1
    assert diagnostics["physical_parts"] == 1
    assert diagnostics["rows_received"] == 1
    assert json.loads(json.dumps(diagnostics))["unique_sources"] == 1


def test_working_fetch_protocol_probe_preserves_astropy_int64_source_id():
    class _AstroqueryLikeJob:
        def __init__(self):
            self._phase = "COMPLETED"

        def get_phase(self, *, update=False):
            assert update is False
            return self._phase

        def get_results(self):
            return Table(
                {
                    "source_id": np.asarray([9_007_199_254_740_993], dtype=np.int64),
                    "ra": np.asarray([12.0], dtype=np.float64),
                    "dec": np.asarray([-3.0], dtype=np.float64),
                    "phot_g_mean_mag": np.asarray([15.1], dtype=np.float64),
                }
            )

    client = _ScriptedAsyncTapClient([_AstroqueryLikeJob()])
    catalog, diagnostics = asyncio.run(
        gq.fetch_gaia_working_catalog(
            [(12.0, -3.0, 0.5)],
            max_radius_deg=1.0,
            providers=[_working_provider(client)],
            require_complete_coverage=False,
        )
    )

    assert catalog.source_ids.tolist() == ["9007199254740993"]
    assert diagnostics["rows_received"] == 1


def test_complete_coverage_rejects_completed_phase_without_query_status():
    class _CompletedButStatuslessJob:
        _phase = "COMPLETED"

        def get_phase(self, *, update=False):
            assert update is False
            return self._phase

        def get_results(self):
            return [_working_row("9007199254740992", 12.0, -3.0, 15.1)]

    rejected = _ScriptedAsyncTapClient([_CompletedButStatuslessJob()])
    accepted = _ScriptedAsyncTapClient(
        [_AsyncTapJob([_working_row("9007199254740993", 12.0, -3.0, 15.1)])]
    )

    catalog, diagnostics = asyncio.run(
        gq.fetch_gaia_working_catalog(
            [(12.0, -3.0, 0.5)],
            max_radius_deg=1.0,
            providers=[
                _working_provider(rejected, "first"),
                _working_provider(accepted, "second"),
            ],
            require_complete_coverage=True,
        )
    )

    assert catalog.source_ids.tolist() == ["9007199254740993"]
    assert len(rejected.calls) == len(accepted.calls) == 1
    assert diagnostics["provider_attempts"] == 2
    assert diagnostics["provider_failures"][0]["provider"] == "first"
    assert "9007199254740992" not in json.dumps(diagnostics)


def test_tap_result_capture_preserves_query_status_from_same_response():
    class _Response:
        def __init__(self, body):
            self.body = body
            self.read_calls = 0
            self.status = 200
            self.reason = "OK"

        def read(self, *_args, **_kwargs):
            self.read_calls += 1
            return self.body

        def getheaders(self):
            return []

    class _ConnectionHandler:
        def __init__(self):
            self.calls = []
            self.response = _Response(_VOTABLE_OK)

        def execute_tapget(self, subcontext, **_kwargs):
            self.calls.append(subcontext)
            return self.response

    class _AstroqueryLikeJob:
        def __init__(self, connection_handler, source_id):
            self.connHandler = connection_handler
            self.source_id = source_id
            self._phase = "COMPLETED"
            self._results = None

        def get_phase(self, *, update=False):
            assert update is False
            return self._phase

        def get_results(self):
            if self._results is None:
                response = self.connHandler.execute_tapget(
                    "/async/job-id/results/result"
                )
                response.read()
                self._results = Table(
                    {
                        "source_id": np.asarray(
                            [self.source_id], dtype=np.int64
                        ),
                        "ra": np.asarray([123.5], dtype=np.float64),
                        "dec": np.asarray([-22.25], dtype=np.float64),
                        "phot_g_mean_mag": np.asarray([15.1], dtype=np.float64),
                    }
                )
            return self._results

    connection_handler = _ConnectionHandler()
    result_capture = gq._TapJobConnectionAdapter(connection_handler)
    jobs = [
        _AstroqueryLikeJob(result_capture, 6_917_529_027_641_081_856),
        _AstroqueryLikeJob(result_capture, 9_007_199_254_740_993),
    ]

    class _EagerClient:
        def __init__(self, jobs):
            self.jobs = list(jobs)

        async def launch_job_async(
            self, _query, *, maxrec, dump_to_file, output_format
        ):
            assert maxrec == 200_000
            assert dump_to_file is False
            assert output_format == "votable"
            # Stock TapPlus with background=False may download before returning
            # its Job, so the per-client adapter must already capture this body.
            job = self.jobs.pop(0)
            job.get_results()
            return job

    client = _EagerClient(jobs)
    client._grandgousier_result_capture = result_capture
    first_catalog, first_diagnostics = asyncio.run(
        gq.fetch_gaia_working_catalog(
            [(123.5, -22.25, 0.5)],
            max_radius_deg=1.0,
            providers=[_working_provider(client)],
            require_complete_coverage=True,
        )
    )
    second_catalog, second_diagnostics = asyncio.run(
        gq.fetch_gaia_working_catalog(
            [(123.5, -22.25, 0.5)],
            max_radius_deg=1.0,
            providers=[_working_provider(client)],
            require_complete_coverage=True,
        )
    )

    assert first_catalog.source_ids.tolist() == ["6917529027641081856"]
    assert second_catalog.source_ids.tolist() == ["9007199254740993"]
    assert connection_handler.calls == [
        "/async/job-id/results/result",
        "/async/job-id/results/result",
    ]
    assert connection_handler.response.read_calls == 2
    assert first_diagnostics["coverage_complete"] is True
    assert second_diagnostics["coverage_complete"] is True


@pytest.mark.parametrize("trailing_status", ["OVERFLOW", "ERROR"])
def test_tap_result_capture_scans_query_status_across_read_fragments(trailing_status):
    class _ChunkedResponse:
        def __init__(self, chunks):
            self.chunks = list(chunks)

        def read(self, *_args, **_kwargs):
            return self.chunks.pop(0) if self.chunks else b""

    class _Owner:
        _grandgousier_query_status = None

    body = _make_votable_result(
        [(9007199254740993, 12.0, -3.0, 18.0)],
        trailing_status=trailing_status,
    )
    marker = f'value="{trailing_status}"'.encode("ascii")
    split = body.rfind(marker) + len(marker) - 2
    response = _ChunkedResponse([body[:split], body[split:]])
    owner = _Owner()
    adapter = gq._TapResultResponseAdapter(response, owner)

    assert adapter.read(4096) == body[:split]
    assert owner._grandgousier_query_status == "OK"
    assert adapter.read(4096) == body[split:]
    assert owner._grandgousier_query_status == trailing_status

    next_response = _ChunkedResponse(
        [_make_votable_result([(2, 12.0, -3.0, 18.0)])]
    )
    next_adapter = gq._TapResultResponseAdapter(next_response, owner)
    next_adapter.read(4096)
    assert owner._grandgousier_query_status == "OK"


def test_tap_result_capture_scans_gzip_query_status_across_read_fragments():
    class _ChunkedResponse:
        def __init__(self, chunks):
            self.chunks = list(chunks)

        def read(self, *_args, **_kwargs):
            return self.chunks.pop(0) if self.chunks else b""

    class _Owner:
        _grandgousier_query_status = None

    compressed = gzip.compress(
        _make_votable_result(
            [(9007199254740993, 12.0, -3.0, 18.0)],
            trailing_status="OVERFLOW",
        )
    )
    response = _ChunkedResponse([compressed[:1], compressed[1:12], compressed[12:]])
    owner = _Owner()
    adapter = gq._TapResultResponseAdapter(response, owner)

    returned = [
        adapter.read(1),
        adapter.read(11),
        adapter.read(len(compressed)),
    ]

    assert b"".join(returned) == compressed
    assert owner._grandgousier_query_status == "OVERFLOW"


@pytest.mark.parametrize("query_status", [None, "ERROR"])
def test_working_fetch_discards_rows_without_explicit_success_before_fallback(query_status):
    rejected = _ScriptedAsyncTapClient(
        [
            _AsyncTapJob(
                [_working_row("9007199254740992", 12.0, -3.0, 15.1)],
                query_status=query_status,
            )
        ]
    )
    accepted = _ScriptedAsyncTapClient(
        [
            _AsyncTapJob(
                [_working_row("9007199254740993", 12.0, -3.0, 15.1)],
                query_status="OK",
            )
        ]
    )

    catalog, diagnostics = asyncio.run(
        gq.fetch_gaia_working_catalog(
            [(12.0, -3.0, 0.5)],
            max_radius_deg=1.0,
            providers=[
                _working_provider(rejected, "first"),
                _working_provider(accepted, "second"),
            ],
            require_complete_coverage=True,
        )
    )

    assert catalog.source_ids.tolist() == ["9007199254740993"]
    assert len(rejected.calls) == len(accepted.calls) == 1
    assert diagnostics["provider_attempts"] == 2
    assert diagnostics["provider_failures"][0]["provider"] == "first"
    assert "9007199254740992" not in json.dumps(diagnostics)


def test_fetch_reports_raw_and_exact_unique_footprints():
    client = _ScriptedAsyncTapClient(
        [_AsyncTapJob([_working_row("1", 12.0, -3.0, 15.0)])]
    )
    catalog, diagnostics = asyncio.run(
        gq.fetch_gaia_working_catalog(
            [(12.0, -3.0, 0.5), (12.0, -3.0, 0.5)],
            max_radius_deg=1.0,
            providers=[_working_provider(client)],
        )
    )

    assert len(catalog) == 1
    assert diagnostics["raw_cones"] == 2
    assert diagnostics["unique_footprints"] == 1
    assert diagnostics["logical_queries"] == 1
    assert diagnostics["physical_parts"] == 1
    assert len(client.calls) == 1


def _spy_on_default_working_provider(monkeypatch, client):
    build_calls = []

    def build_provider(timeout_sec):
        build_calls.append(timeout_sec)
        return [_working_provider(client)]

    monkeypatch.setattr(gq, "_build_gaia_working_catalog_providers", build_provider)
    return build_calls


@pytest.mark.parametrize(
    ("cones", "max_radius_deg", "message"),
    [
        ([(12.0, -3.0, 1.01)], 1.0, "individual Gaia cone exceeds"),
        (
            [(20.0 * i, 30.0, 0.25) for i in range(9)],
            5.0,
            "bounded cover plan",
        ),
        (
            [(0.0, 0.0, 0.1), (180.0, 0.0, 0.1)],
            180.0,
            "geometry is indeterminate",
        ),
    ],
    ids=["oversized-individual", "unprovable-cover-plan", "indeterminate-antipodal"],
)
def test_fetch_rejects_unsafe_field_geometry_before_provider_creation(
    monkeypatch, cones, max_radius_deg, message
):
    client = _ScriptedAsyncTapClient([])
    build_calls = _spy_on_default_working_provider(monkeypatch, client)

    with pytest.raises(ValueError, match=message):
        asyncio.run(
            gq.fetch_gaia_working_catalog(
                cones,
                max_radius_deg=max_radius_deg,
            )
        )

    assert build_calls == []
    assert client.calls == []


@pytest.mark.parametrize(
    ("max_radius_deg", "error_type"),
    [
        (0.0, ValueError),
        (-1.0, ValueError),
        (float("nan"), ValueError),
        (float("inf"), ValueError),
        (True, TypeError),
    ],
)
def test_fetch_rejects_nonpositive_or_nonfinite_radius_cap_before_provider_use(
    max_radius_deg, error_type
):
    client = _ScriptedAsyncTapClient([])

    with pytest.raises(error_type, match="max_radius_deg must be finite and positive"):
        asyncio.run(
            gq.fetch_gaia_working_catalog(
                [(12.0, -3.0, 0.5)],
                max_radius_deg=max_radius_deg,
                providers=[_working_provider(client)],
            )
        )

    assert client.calls == []


def test_fetch_requires_explicit_radius_cap():
    with pytest.raises(TypeError, match="max_radius_deg"):
        gq.fetch_gaia_working_catalog([(12.0, -3.0, 0.5)])


def test_http_async_tap_transport_submits_maxrec_and_reads_results_in_memory(monkeypatch):
    post_calls = []
    get_calls = []

    def fake_post(url, *, data, headers, timeout, allow_redirects):
        post_calls.append(
            {
                "url": url,
                "data": data,
                "headers": headers,
                "timeout": timeout,
                "allow_redirects": allow_redirects,
            }
        )
        return _FakeResponse(
            b"",
            status_code=303,
            headers={"Location": "https://tap.invalid/async/job-1"},
        )

    responses = [
        _FakeResponse(b"COMPLETED", content_type="text/plain"),
        _FakeResponse(_VOTABLE_OK, content_type="application/x-votable+xml"),
    ]

    def fake_get(url, *, headers, timeout):
        get_calls.append({"url": url, "headers": headers, "timeout": timeout})
        if not responses:
            raise AssertionError("unexpected extra async TAP GET")
        return responses.pop(0)

    monkeypatch.setattr(gq.requests, "post", fake_post)
    monkeypatch.setattr(gq.requests, "get", fake_get)
    job = gq._HttpAsyncTapClient("https://tap.invalid/tap").launch_job_async(
        "SELECT source_id, ra, dec, phot_g_mean_mag FROM gaiadr3.gaia_source",
        maxrec=123_456,
        dump_to_file=False,
        output_format="votable",
    )

    assert post_calls[0]["url"] == "https://tap.invalid/tap/async"
    assert post_calls[0]["data"]["PHASE"] == "RUN"
    assert post_calls[0]["data"]["MAXREC"] == "123456"
    assert post_calls[0]["data"]["FORMAT"] == "votable"
    assert post_calls[0]["allow_redirects"] is False
    assert [call["url"] for call in get_calls] == [
        "https://tap.invalid/async/job-1/phase",
        "https://tap.invalid/async/job-1/results/result",
    ]
    rows = job.get_results()
    assert rows[0]["source_id"] == "6917529027641081856"
    assert job.response.complete is True


@pytest.mark.parametrize("overflow_status", ["OVERFLOW", "MAXREC"])
def test_async_overflow_or_maxrec_splits_to_disjoint_bands_and_deduplicates(overflow_status):
    client = _ScriptedAsyncTapClient(
        [_AsyncTapJob([], query_status=overflow_status, complete=False)]
        + [
            _AsyncTapJob([_working_row("7", 0.0, 0.0, 15.0)])
            for _ in range(2)
        ]
    )
    catalog, diagnostics = asyncio.run(
        gq.fetch_gaia_working_catalog(
            [(0.0, 0.0, 1.0)],
            max_radius_deg=1.0,
            providers=[_working_provider(client)],
            maxrec=1000,
        )
    )

    assert len(client.calls) == 3
    assert diagnostics["logical_queries"] == 1
    assert diagnostics["physical_parts"] == 3
    assert diagnostics["overflow_splits"] == 1
    assert diagnostics["overflow_events"][0]["query_status"] == overflow_status
    assert catalog.source_ids.tolist() == ["7"]
    assert diagnostics["rows_received"] == 2
    initial, lower, upper = [call["query"] for call in client.calls]
    assert lower == initial + " AND dec < 0"
    assert upper == initial + " AND dec >= 0"


def test_spatial_subdivision_bounds_handle_ra_wrap_and_polar_cones():
    wrap = gq._split_gaia_dec_band((359.9, 0.0, 0.2), (None, None))
    pole = gq._split_gaia_dec_band((10.0, 89.9, 0.3), (None, None))
    assert wrap == ((None, 0.0), (0.0, None))
    assert pole is not None
    assert pole[0][0] is pole[1][1] is None
    assert pole[0][1] == pole[1][0] == pytest.approx(89.8)


def test_provider_failure_does_not_trigger_spatial_subdivision_or_leak_error_text():
    failed_client = _ScriptedAsyncTapClient([RuntimeError("provider-body-marker")])
    fallback_client = _ScriptedAsyncTapClient(
        [_AsyncTapJob([_working_row("9", 12.0, 15.0, 15.0)])]
    )
    catalog, diagnostics = asyncio.run(
        gq.fetch_gaia_working_catalog(
            [(12.0, 15.0, 0.25)],
            max_radius_deg=0.5,
            providers=[
                _working_provider(failed_client, "first"),
                _working_provider(fallback_client, "second"),
            ],
        )
    )

    assert len(failed_client.calls) == len(fallback_client.calls) == 1
    assert diagnostics["physical_parts"] == 1
    assert diagnostics["provider_attempts"] == 2
    assert diagnostics["overflow_splits"] == 0
    assert diagnostics["provider_failures"][0]["provider"] == "first"
    assert "provider-body-marker" not in json.dumps(diagnostics)
    assert catalog.source_ids.tolist() == ["9"]


def test_later_spatial_part_failure_discards_all_partial_rows():
    client = _ScriptedAsyncTapClient(
        [
            _AsyncTapJob([], query_status="OVERFLOW", complete=False),
            _AsyncTapJob([_working_row("12345678901234567890", 0.0, 0.0, 15.0)]),
            RuntimeError("late-provider-body-marker"),
        ]
    )

    with pytest.raises(gq.GaiaWorkingCatalogFetchError) as excinfo:
        asyncio.run(
            gq.fetch_gaia_working_catalog(
                [(0.0, 0.0, 1.0)],
                max_radius_deg=1.0,
                providers=[_working_provider(client)],
                maxrec=1000,
            )
        )

    assert len(client.calls) == 3
    assert excinfo.value.diagnostics["rows_received"] == 1
    assert excinfo.value.diagnostics["partial_rows_discarded"] is True
    assert "12345678901234567890" not in str(excinfo.value)
    assert "12345678901234567890" not in json.dumps(excinfo.value.diagnostics)
    assert "late-provider-body-marker" not in json.dumps(excinfo.value.diagnostics)


def _exhaustive_working_catalog_match(catalog, query_ra, query_dec, radius_arcsec):
    indices = np.full(len(query_ra), -1, dtype=np.int64)
    separations = np.full(len(query_ra), np.inf, dtype=np.float64)
    for query_index, (ra, dec) in enumerate(zip(query_ra, query_dec)):
        delta_ra = np.deg2rad(np.remainder(catalog.ra_deg - ra + 180.0, 360.0) - 180.0)
        query_dec_rad = np.deg2rad(dec)
        catalog_dec_rad = np.deg2rad(catalog.dec_deg)
        query_cos_dec = 0.0 if abs(dec) == 90.0 else np.cos(query_dec_rad)
        catalog_cos_dec = np.cos(catalog_dec_rad)
        catalog_cos_dec[np.abs(catalog.dec_deg) == 90.0] = 0.0
        haversine = np.sin((catalog_dec_rad - query_dec_rad) / 2.0) ** 2 + (
            query_cos_dec * catalog_cos_dec * np.sin(delta_ra / 2.0) ** 2
        )
        np.clip(haversine, 0.0, 1.0, out=haversine)
        distances = 2.0 * np.arctan2(np.sqrt(haversine), np.sqrt(1.0 - haversine))
        distances *= 180.0 * 3600.0 / np.pi
        nearest = int(np.argmin(distances))
        if distances[nearest] <= radius_arcsec + 1e-9:
            indices[query_index] = nearest
            separations[query_index] = distances[nearest]
    return indices, separations


def test_working_catalog_neighbor_search_matches_exhaustive_random_oracle():
    rng = np.random.default_rng(104_729)
    source_count = 73
    source_ra = rng.uniform(0.0, 360.0, source_count)
    source_dec = np.rad2deg(np.arcsin(rng.uniform(-1.0, 1.0, source_count)))
    rows = [
        _working_row(str(source_count - index), ra, dec, 15.0)
        for index, (ra, dec) in enumerate(zip(source_ra, source_dec))
    ]
    catalog = gq.GaiaWorkingCatalog(rows)
    query_ra = np.concatenate((rng.uniform(-720.0, 720.0, 24), [359.999, 0.001, 45.0]))
    query_dec = np.concatenate((rng.uniform(-90.0, 90.0, 24), [0.0, 0.0, 89.999]))

    for radius_arcsec in (0.01, 12_000.0, 500_000.0):
        actual_indices, actual_separations = catalog.match_nearest(
            query_ra,
            query_dec,
            radius_arcsec=radius_arcsec,
        )
        expected_indices, expected_separations = _exhaustive_working_catalog_match(
            catalog,
            query_ra,
            query_dec,
            radius_arcsec,
        )
        assert actual_indices.tolist() == expected_indices.tolist()
        np.testing.assert_allclose(
            actual_separations,
            expected_separations,
            rtol=1e-10,
            atol=1e-8,
        )


def test_working_catalog_neighbor_search_ties_wrap_poles_and_radius_boundary():
    tied_catalog = gq.GaiaWorkingCatalog(
        [
            _working_row("20", 359.0, 0.0, 15.0),
            _working_row("3", 1.0, 0.0, 15.0),
            _working_row("12", 200.0, 90.0, 15.0),
            _working_row("5", 10.0, 90.0, 15.0),
            _working_row("2", 10.0, 89.999, 15.0),
        ]
    )
    query_ra = np.asarray([0.0, 123.0, 0.0])
    query_dec = np.asarray([0.0, 90.0, 0.0])
    actual_indices, actual_separations = tied_catalog.match_nearest(
        query_ra,
        query_dec,
        radius_arcsec=7_200.0,
    )
    expected_indices, expected_separations = _exhaustive_working_catalog_match(
        tied_catalog,
        query_ra,
        query_dec,
        7_200.0,
    )

    assert actual_indices.tolist() == expected_indices.tolist()
    assert tied_catalog.source_ids[actual_indices[0]] == "3"
    assert tied_catalog.source_ids[actual_indices[1]] == "5"
    assert actual_separations == pytest.approx(expected_separations, abs=1e-8)

    boundary_catalog = gq.GaiaWorkingCatalog([_working_row("1", 1.0 / 3600.0, 0.0, 15.0)])
    boundary_indices, boundary_separations = boundary_catalog.match_nearest(
        [0.0],
        [0.0],
        radius_arcsec=1.0,
    )
    outside_indices, outside_separations = boundary_catalog.match_nearest(
        [0.0],
        [0.0],
        radius_arcsec=0.99,
    )
    assert boundary_indices.tolist() == [0]
    assert boundary_separations[0] == pytest.approx(1.0, abs=1e-8)
    assert outside_indices.tolist() == [-1]
    assert np.isinf(outside_separations[0])


def test_working_catalog_neighbor_search_scales_to_field_catalog():
    rng = np.random.default_rng(65_537)
    source_count = 84_000
    query_count = 2_000
    source_ra = rng.uniform(0.0, 360.0, source_count)
    source_dec = np.rad2deg(np.arcsin(rng.uniform(-1.0, 1.0, source_count)))
    catalog = gq.GaiaWorkingCatalog(
        _working_row(str(index + 1), ra, dec, 15.0)
        for index, (ra, dec) in enumerate(zip(source_ra, source_dec))
    )
    query_ra = rng.uniform(0.0, 360.0, query_count)
    query_dec = np.rad2deg(np.arcsin(rng.uniform(-1.0, 1.0, query_count)))
    query_ra[:10] = source_ra[:10]
    query_dec[:10] = source_dec[:10]

    indices, separations = catalog.match_nearest(
        query_ra,
        query_dec,
        radius_arcsec=0.1,
    )

    assert len(catalog) == 84_000
    assert len(query_ra) == 2_000
    assert len(query_ra) * len(catalog) > 100_000_000
    assert indices[:10].tolist() == list(range(10))
    assert separations[:10].tolist() == pytest.approx([0.0] * 10, abs=1e-8)
    assert np.all(indices[10:] == -1)
    assert np.all(np.isinf(separations[10:]))


def test_working_catalog_candidate_work_limit_and_spatial_cache_lifecycle():
    catalog = gq.GaiaWorkingCatalog(
        [_working_row(str(index + 1), index * 0.001, 0.0, 15.0) for index in range(8)]
    )
    with pytest.raises(ValueError, match="max_pair_comparisons"):
        catalog.match_nearest(
            [0.0],
            [0.0],
            radius_arcsec=60.0,
            max_pair_comparisons=2,
        )

    catalog.match_nearest([0.0], [0.0], radius_arcsec=60.0)
    assert catalog._spatial_index is not None
    catalog.clear()
    assert catalog._spatial_index is None

    catalog = gq.GaiaWorkingCatalog([_working_row("1", 1.0, 2.0, 15.0)])
    catalog.match_nearest([1.0], [2.0], radius_arcsec=1.0)
    assert catalog._spatial_index is not None
    catalog.close()
    assert catalog._spatial_index is None
