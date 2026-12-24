from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from grandgousier.catalogs import gaia_query as gq
from grandgousier.catalogs.gaia_uws import MAX_DIAGNOSTIC_BYTES, TapJobError

BASE = "https://tap.invalid/tap"
JOB_PATH = "/tap/async/private-job-id"
JOB_QUERY = "?token=private-link-token"
JOB = f"{BASE.removesuffix('/tap')}{JOB_PATH}"
STATEMENT_TIMEOUT = b"canceling statement due to statement timeout"
ADQL = "SELECT source_id FROM gaiadr3.gaia_source WHERE CIRCLE('ICRS', 123.456789, 2.33, 0.4)"


class Response:
    def __init__(self, content=b"", status=200, **headers):
        self.content = content
        self.status_code = status
        self.encoding = "utf-8"
        self.headers = headers
        self.bytes_read = 0
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        self.closed = True

    def iter_content(self, *, chunk_size):
        for offset in range(0, len(self.content), chunk_size):
            chunk = self.content[offset:offset + chunk_size]
            self.bytes_read += len(chunk)
            yield chunk


def _transport(monkeypatch, gets, *, submit=None, max_wait_sec=20, queries=None):
    calls = []
    pending = iter(gets)

    def post(url, **kwargs):
        assert url == f"{BASE}/async"
        assert kwargs["allow_redirects"] is False
        path = JOB_PATH
        query = kwargs["data"]["QUERY"]
        if queries is None:
            assert query == ADQL
        else:
            queries.append(query)
            path = f"{path}-{len(queries)}"
        return submit or Response(status=303, Location=f"{path}{JOB_QUERY}")

    def get(url, **kwargs):
        calls.append((url, kwargs))
        outcome = next(pending)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr(gq.requests, "post", post)
    monkeypatch.setattr(gq.requests, "get", get)
    monkeypatch.setattr(gq, "time", SimpleNamespace(monotonic=lambda: 1.0, sleep=lambda _: None))
    return gq._HttpAsyncTapClient(BASE, max_wait_sec=max_wait_sec), calls


def _diagnostic(client):
    with pytest.raises(TapJobError) as failure:
        client.launch_job_async(ADQL, maxrec=10)
    diagnostics = {"provider_failures": [], "provider_failures_omitted": 0}
    gq._record_provider_failure(diagnostics, "gaia_aip_async", failure.value)
    return failure.value, diagnostics["provider_failures"][0]


def _description(message, *, code=""):
    return Response(
        f"""<uws:job xmlns:uws="http://www.ivoa.net/xml/UWS/v1.0">
        <uws:executionDuration>30</uws:executionDuration>
        <uws:parameters><uws:parameter id="QUERY">{ADQL}</uws:parameter></uws:parameters>
        <uws:errorSummary type="fatal" hasDetail="true" sqlstate="{code}">
          <uws:message>{message}</uws:message>
        </uws:errorSummary>
        </uws:job>""".encode()
    )


def test_terminal_statement_timeout_retains_structured_safe_cause(monkeypatch):
    description = _description("Job execution failed")
    detail = Response(
        b'<v:VOTABLE xmlns:v="http://www.ivoa.net/xml/VOTable/v1.3"><v:RESOURCE>'
        b'<v:INFO name="SQLSTATE" value="57014"/>'
        b'<v:INFO name="QUERY_STATUS" value="ERROR">ERROR: ' + STATEMENT_TIMEOUT +
        b'; expected &lt;=, &lt;&gt; or &gt;; authorization=Bearer private-bearer; '
        b'password="private credential"; token=private-secret; '
        b'/tap/async/private-job-id?token=private-link-token; '
        b'https://username:private-password@tap.invalid/other/raw-job; ' + ADQL.encode() +
        b'</v:INFO><v:TABLE>9876543210123456789</v:TABLE></v:RESOURCE></v:VOTABLE>'
    )
    client, calls = _transport(
        monkeypatch, [Response(b"QUEUED"), Response(b"EXECUTING"), Response(b"ERROR"),
                      description, detail]
    )

    exc, record = _diagnostic(client)

    assert exc.category == "statement_timeout"
    assert [url for url, _ in calls] == [
        f"{JOB}{suffix}{JOB_QUERY}" for suffix in ("/phase", "/phase", "/phase", "", "/error")
    ]
    assert description.closed and detail.closed
    assert all(
        options["stream"] is True and options["allow_redirects"] is False
        and 0 < options["timeout"] <= 3.0
        for _, options in calls[-2:]
    )
    message = record["server_message"]
    assert record == {
        "provider": "gaia_aip_async", "error": f"TapJobError: {exc}: {message}",
        "category": "statement_timeout", "stage": "phase", "phase": "ERROR",
        "http_status": 200, "server_error_code": "57014", "server_message": message,
        "executionduration": 30,
    }
    assert STATEMENT_TIMEOUT.decode() in message and "<=, <> or >" in message
    assert len(message) <= 240
    serialized = json.dumps(record)
    for private in (
        "private-", "private credential", "/tap/async", "https://", "<v:VOTABLE",
        "123.456789", "SELECT", "9876543210123456789",
    ):
        assert private not in serialized


def test_confirmed_uws_timeout_reaches_acquisition_and_splits_once(monkeypatch):
    complete = (
        b'<VOTABLE><RESOURCE><INFO name="QUERY_STATUS" value="OK"/>'
        b'<TABLE><FIELD name="source_id"/><FIELD name="ra"/><FIELD name="dec"/>'
        b'<FIELD name="phot_g_mean_mag"/><DATA><TABLEDATA/></DATA></TABLE></RESOURCE></VOTABLE>'
    )
    queries = []
    client, calls = _transport(
        monkeypatch,
        [
            Response(b"QUEUED"),
            Response(b"EXECUTING"),
            Response(b"ERROR"),
            _description("Asynchronous database execution failed"),
            Response(STATEMENT_TIMEOUT),
            Response(b"COMPLETED"),
            Response(complete),
            Response(b"COMPLETED"),
            Response(complete),
        ],
        queries=queries,
    )
    catalog, diagnostics = asyncio.run(
        gq.fetch_gaia_working_catalog(
            [(125.0, 15.0, 0.5)],
            max_radius_deg=0.6,
            max_physical_parts=3,
            max_subdivision_depth=1,
            providers=[gq._GaiaTapProvider("gaia_aip_async", client)],
            require_complete_coverage=True,
        )
    )
    with catalog:
        assert len(catalog) == 0
        assert diagnostics["coverage_complete"] is True
    assert diagnostics["statement_timeout_splits"] == 1
    assert diagnostics["overflow_splits"] == 0
    assert diagnostics["physical_parts"] == diagnostics["provider_attempts"] == len(set(queries)) == 3
    assert len(calls) == 9
    record, = diagnostics["provider_failures"]
    assert record["category"] == "statement_timeout"
    assert record["executionduration"] == 30
    assert record["server_message"] == STATEMENT_TIMEOUT.decode()


@pytest.mark.parametrize("phase", ["ERROR", "ABORTED", "UNKNOWN"])
@pytest.mark.parametrize("error_resource", ["absent", "http_error", "read_timeout", "oversized"])
def test_failed_error_resource_preserves_original_summary(monkeypatch, phase, error_resource):
    secondary = {
        "absent": Response(b"private-proxy-body", 404),
        "http_error": Response(b"private-proxy-body", 502),
        "read_timeout": gq.requests.exceptions.ReadTimeout(f"{JOB} {STATEMENT_TIMEOUT!r}"),
        "oversized": Response(STATEMENT_TIMEOUT + b" " * (2 * MAX_DIAGNOSTIC_BYTES)),
    }[error_resource]
    client, calls = _transport(
        monkeypatch,
        [Response(phase.encode()), _description("Syntax error near &lt;= or &gt;", code="42601"),
         secondary],
    )

    exc, record = _diagnostic(client)

    assert exc.category == "syntax_error"
    assert record["phase"] == phase
    assert record["http_status"] == 200
    assert record["executionduration"] == 30
    assert record["server_error_code"] == "42601"
    assert record["server_message"] == "Syntax error near <= or >"
    assert calls[-1][0] == f"{JOB}/error{JOB_QUERY}"
    if isinstance(secondary, Response):
        assert secondary.closed
        if error_resource == "oversized":
            assert MAX_DIAGNOSTIC_BYTES < secondary.bytes_read < len(secondary.content)
        else:
            assert secondary.bytes_read == 0


@pytest.mark.parametrize(
    ("detail", "category", "code"),
    [
        (b"Invalid ADQL near <=", "syntax_error", None),
        (
            b"""<e:error xmlns:e="urn:example"><e:message>Permission denied</e:message>
            <e:code>42501</e:code></e:error>""",
            "access_error",
            "42501",
        ),
        (b"Unknown column", "schema_error", None),
        (b"Job quota exceeded", "quota_error", None),
        (b"Query canceled (SQLSTATE: 57014)", "server_error", "57014"),
        (b"Timeout waiting for an unrelated service", "server_error", None),
        (b'<error code="EXECUTION_DURATION_EXCEEDED"/>',
         "statement_timeout", "EXECUTION_DURATION_EXCEEDED"),
    ],
)
def test_error_document_and_timeout_evidence(monkeypatch, detail, category, code):
    client, _ = _transport(
        monkeypatch, [Response(b"ERROR"), Response(b"<malformed"), Response(detail)],
    )
    exc, record = _diagnostic(client)
    assert exc.category == record["category"] == category
    assert record["server_error_code"] == code
    assert record["executionduration"] is None


@pytest.mark.parametrize(
    ("phase", "stage"), [(b"EXECUTING", "phase"), (b"COMPLETED", "result")],
)
def test_read_timeout_is_transport_and_does_not_fetch_job_diagnostics(monkeypatch, phase, stage):
    transport_error = gq.requests.exceptions.ReadTimeout(
        f"{STATEMENT_TIMEOUT.decode()} at {JOB}?token=private-secret"
    )
    client, calls = _transport(monkeypatch, [Response(phase), transport_error])
    exc, record = _diagnostic(client)
    assert (exc.category, record["stage"], record["phase"]) == ("read_timeout", stage, phase.decode())
    assert record["http_status"] is None and record["server_message"] is None
    assert "private" not in json.dumps(record) and "statement timeout" not in record["error"]
    assert len(calls) == 2


@pytest.mark.parametrize(
    ("stage", "phase", "status"), [("submission", None, 503), ("phase", None, 502),
                                   ("result", "COMPLETED", 429)],
)
def test_http_failure_reports_status_not_response_text(monkeypatch, stage, phase, status):
    failure = Response(STATEMENT_TIMEOUT + b"; token=private-secret", status)
    gets = [failure] if stage == "phase" else [Response(b"COMPLETED"), failure]
    client, calls = _transport(monkeypatch, gets, submit=failure if stage == "submission" else None)
    exc, record = _diagnostic(client)
    assert (exc.category, record["stage"], record["phase"]) == ("http_error", stage, phase)
    assert record["http_status"] == status and record["server_message"] is None
    assert len(calls) == {"submission": 0, "phase": 1, "result": 2}[stage]
    assert "private" not in json.dumps(record)


def test_wait_budget_and_untyped_errors_are_not_statement_timeouts(monkeypatch):
    client, calls = _transport(monkeypatch, [Response(b"QUEUED")], max_wait_sec=0)
    exc, record = _diagnostic(client)
    assert (exc.category, record["stage"], record["phase"]) == ("wait_budget", "wait", "QUEUED")
    assert len(calls) == 1
    diagnostics = {"provider_failures": [], "provider_failures_omitted": 0}
    untyped = RuntimeError(STATEMENT_TIMEOUT.decode())
    for _ in range(101):
        gq._record_provider_failure(diagnostics, "gaia_ari_async", untyped)
    assert len(diagnostics["provider_failures"]) == 100
    assert diagnostics["provider_failures_omitted"] == 1
    assert diagnostics["provider_failures"][0]["category"] == "provider_error"
    assert "statement timeout" not in json.dumps(diagnostics)


def test_completed_result_error_does_not_prove_a_terminal_statement_timeout(monkeypatch):
    detail = Response(
        b'<VOTABLE><RESOURCE><INFO name="QUERY_STATUS" value="ERROR">' + STATEMENT_TIMEOUT +
        b'</INFO></RESOURCE></VOTABLE>'
    )
    client, calls = _transport(monkeypatch, [Response(b"COMPLETED"), detail])
    exc, record = _diagnostic(client)
    assert exc.category == "server_error"
    assert record["phase"] == "COMPLETED" and record["stage"] == "result"
    assert record["server_message"] == STATEMENT_TIMEOUT.decode()
    assert len(calls) == 2
