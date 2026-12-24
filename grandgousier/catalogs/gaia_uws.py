"""Bounded, in-memory diagnostics for the UWS resources of a submitted TAP job."""

from __future__ import annotations

import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from html import unescape

from grandgousier.logging_utils import sanitize_diagnostic_text

TERMINAL_ERROR_PHASES = frozenset({"ERROR", "ABORTED", "UNKNOWN"})
MAX_DIAGNOSTIC_BYTES = 16_384
_MAX_MESSAGE_LENGTH = 240

_LINK = re.compile(
    r"""(?i)(?:(?:\b[a-z][a-z0-9+.-]*:)?//|"""
    r"""(?<![\w/])(?:[\w.:%~-]+)?(?:/[\w.%~-]+)*/async/|\basync/)[^\s<>'"]+"""
)
_PRIVATE_DETAIL = re.compile(
    r"(?im)<(?:[!/?]|[a-z_][\w:.-]*(?:\s+[\w:.-]+\s*=|\s*/?>))"
    r"|\b(?:select\s+|with\s+\w+\s+as\s*\()"
    r"|\b(?:adql|query|statement)\s*[:=]\s*['\"(]*\s*(?=(?:select|with|where)\b)"
    r"|\b(?:cookie|set-cookie)\s*[:=]"
    r"|\b(?:contains|intersects|circle|point|polygon|box|distance)\s*\("
    r"|\bsource_id\s*,\s*ra\s*,\s*dec\b"
    r"|^\s*[+-]?\d+(?:\.\d+)?\s*,\s*[+-]?\d"
)
_COORDINATE = re.compile(
    r"(?i)(\b(?:ra|dec)\s*(?:<=|>=|<>|!=|[=<>])\s*)"
    r"[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?"
)
_NUMERIC_PAYLOAD = re.compile(r"(?i)(?<![\w.])(?:[+-]?\d*\.\d+(?:e[+-]?\d+)?|\d{12,})(?![\w.])")


def safe_server_message(value: str, *, job_path: str = "") -> str:
    """Keep the diagnostic prefix and operators, not echoed queries, rows, or markup."""
    text = _LINK.sub("[link omitted]", unescape(value[:MAX_DIAGNOSTIC_BYTES]))
    if path := job_path.rstrip("/"):
        text = re.sub(re.escape(path) + r"""[^\s<>'"]*""", "[link omitted]", text)
    if cutoff := _PRIVATE_DETAIL.search(text):
        text = text[:cutoff.start()].strip()
    text = _COORDINATE.sub(r"\1[coordinate omitted]", text)
    text = _NUMERIC_PAYLOAD.sub("[number omitted]", text)
    text = re.sub(r"(?i)\b(?:bearer|basic)\s+[a-z0-9._~+/=-]{6,}", "[credential omitted]", text)
    text = sanitize_diagnostic_text(text)
    return " ".join(re.sub(r"[\x00-\x1f\x7f]", " ", text).split())


def _local_name(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


def _attr(element: ET.Element, name: str) -> str:
    return next((val for key, val in element.attrib.items() if _local_name(key) == name), "")


def _code(value: str) -> str | None:
    code = value.strip().upper()
    return code if re.fullmatch(r"[A-Z0-9]{5}|[A-Z][A-Z0-9_-]{0,39}", code) else None


def _structured_code(element: ET.Element) -> str | None:
    for name in ("sqlstate", "errorcode", "error_code", "code"):
        value = _attr(element, name) or next(
            (child.text or "" for child in element if _local_name(child.tag) == name), ""
        )
        if code := _code(value):
            return code
    return None


@dataclass(frozen=True)
class _ServerError:
    code: str | None = None
    message: str | None = None


def _server_error(value: str, code: str | None, job_path: str) -> _ServerError:
    message = safe_server_message(value, job_path=job_path)
    if not code and (
        match := re.search(r"\bSQLSTATE\s*[:=]\s*([A-Z0-9]{5})\b", message, re.IGNORECASE)
    ):
        code = match.group(1).upper()
    return _ServerError(code=code, message=message or None)


def _xml_root(body: bytes) -> ET.Element | None:
    # Nothing in these resources needs a DTD. Reject declarations even with
    # UTF-16/32 NUL padding before asking the XML parser to read untrusted text.
    if not body or len(body) > MAX_DIAGNOSTIC_BYTES or b"<!DOCTYPE" in body.replace(b"\0", b""):
        return None
    try:
        return ET.fromstring(body)
    except (ET.ParseError, LookupError, ValueError):
        return None


def _error_element(element: ET.Element, job_path: str) -> _ServerError:
    message = next((child for child in element if _local_name(child.tag) == "message"), element)
    return _server_error(
        message.text or "", _structured_code(element) or _structured_code(message), job_path
    )


def parse_job_description(body: bytes, *, job_path: str = "") -> tuple[_ServerError, int | None]:
    root = _xml_root(body)
    if root is None or _local_name(root.tag) != "job":
        return _ServerError(), None
    detail = _ServerError()
    duration = None
    for child in root:
        name = _local_name(child.tag)
        if name == "errorsummary":
            detail = _error_element(child, job_path)
        elif name == "executionduration":
            value = (child.text or "").strip()
            if re.fullmatch(r"[0-9]{1,10}", value):
                duration = int(value)
    return detail, duration


def parse_error_document(body: bytes, *, job_path: str = "") -> _ServerError:
    if not body or len(body) > MAX_DIAGNOSTIC_BYTES:
        return _ServerError()
    if body.lstrip(b"\xef\xbb\xbf\t\r\n ").startswith(b"<") or body.startswith(
        (b"\xff\xfe", b"\xfe\xff", b"\0")
    ):
        root = _xml_root(body)
        if root is None:
            return _ServerError()
        name = _local_name(root.tag)
        if name in {"error", "errorsummary", "message"}:
            return _error_element(root, job_path)
        if name != "votable":
            return _ServerError()
        # Read only designated status INFOs, never the VOTable data or metadata.
        infos = [
            child
            for parent in root.iter()
            if _local_name(parent.tag) in {"votable", "resource"}
            for child in parent
            if _local_name(child.tag) == "info"
        ]
        for info in infos:
            if (
                _attr(info, "name").strip().upper() == "QUERY_STATUS"
                and _attr(info, "value").strip().upper() == "ERROR"
            ):
                code = _structured_code(info)
                if not code:
                    code = next(
                        (
                            parsed
                            for item in infos
                            if _attr(item, "name").upper() in {"ERROR_CODE", "SQLSTATE"}
                            and (parsed := _code(_attr(item, "value") or item.text or ""))
                        ),
                        None,
                    )
                return _server_error(info.text or "", code, job_path)
        return _ServerError()
    return _server_error(body.decode("utf-8-sig", errors="replace"), None, job_path)


_SERVER_CAUSES = (
    (
        "syntax_error",
        {"42601", "SYNTAX_ERROR", "ADQL_SYNTAX_ERROR"},
        r"\b(?:syntax error|parse error|invalid adql|unexpected token|cannot parse adql)\b",
    ),
    (
        "access_error",
        {"42501", "28000", "28P01", "ACCESS_DENIED", "PERMISSION_DENIED"},
        r"\b(?:permission denied|access denied|unauthori[sz]ed|forbidden|authentication failed)\b",
    ),
    (
        "schema_error",
        {"42P01", "42703", "3F000", "UNDEFINED_TABLE", "UNDEFINED_COLUMN"},
        (
            r"\b(?:(?:unknown|undefined|no such) (?:table|column|schema)|"
            r"(?:table|column|relation|schema)\b.{0,100}\b(?:does not exist|not found))\b"
        ),
    ),
    (
        "quota_error",
        {"QUOTA_EXCEEDED", "RATE_LIMIT_EXCEEDED"},
        r"\b(?:quota\b.{0,60}\b(?:exceeded|exhausted)|too many (?:jobs|requests))\b",
    ),
)
_STATEMENT_LIMIT_CODES = {
    "STATEMENT_TIMEOUT",
    "EXECUTION_TIMEOUT",
    "EXECUTION_DURATION_EXCEEDED",
    "EXECUTIONDURATION_EXCEEDED",
    "EXECUTION_TIME_LIMIT_EXCEEDED",
}
_STATEMENT_TIMEOUT = re.compile(
    r"(?:^|\b(?:error|psqlexception)\s*:\s*)"
    r"(?:cancel(?:l)?ing statement due to statement timeout\b|statement timeout exceeded\b)",
    re.IGNORECASE,
)


def _server_category(detail: _ServerError, *, terminal: bool) -> str:
    for category, codes, pattern in _SERVER_CAUSES:
        if detail.code in codes or re.search(pattern, detail.message or "", re.IGNORECASE):
            return category
    if terminal and (
        detail.code in _STATEMENT_LIMIT_CODES or _STATEMENT_TIMEOUT.search(detail.message or "")
    ):
        return "statement_timeout"
    # SQLSTATE 57014 alone is query cancellation, not necessarily statement timeout.
    return "server_error"


class TapJobError(RuntimeError):
    """A fixed-stage TAP failure with only safe text and primitive report fields."""

    def __init__(
        self,
        *,
        stage: str,
        category: str = "protocol_error",
        phase: str | None = None,
        http_status: int | None = None,
        server_detail: _ServerError | None = None,
        executionduration: int | None = None,
    ):
        server_detail = server_detail or _ServerError()
        self.stage = stage
        self.phase = phase
        self.http_status = http_status
        self.executionduration = executionduration
        self.server_error_code = server_detail.code
        self.server_message = (
            server_detail.message[:_MAX_MESSAGE_LENGTH] if server_detail.message else None
        )
        self.category = (
            _server_category(server_detail, terminal=phase in TERMINAL_ERROR_PHASES)
            if category in {"server_error", "statement_timeout"}
            else category
        )
        phase_text = f" (phase {phase})" if phase else ""
        http_text = f" (HTTP status {http_status})" if http_status is not None else ""
        super().__init__(f"TAP async {stage} {self.category}{phase_text}{http_text}")

    @classmethod
    def terminal(
        cls,
        phase: str,
        http_status: int,
        summary: _ServerError,
        detail: _ServerError,
        executionduration: int | None,
    ) -> TapJobError:
        summary_category = _server_category(summary, terminal=True)
        detail_category = _server_category(detail, terminal=True)
        if (
            detail_category == "server_error" and summary_category != "server_error"
            or detail_category == "statement_timeout"
            and summary_category not in {"server_error", "statement_timeout"}
        ):
            detail, summary = summary, detail
            detail_category, summary_category = summary_category, detail_category
        if summary_category in {"server_error", detail_category}:
            detail = _ServerError(detail.code or summary.code, detail.message or summary.message)
        return cls(
            stage="phase",
            category="server_error",
            phase=phase,
            http_status=http_status,
            server_detail=detail,
            executionduration=executionduration,
        )
