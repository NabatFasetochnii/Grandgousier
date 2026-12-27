"""Site-local operational observing dates without changing UTC observation timestamps."""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

DEFAULT_SITE_TIMEZONES = {"KAO": "Asia/Yekaterinburg"}
DEFAULT_LOCAL_DAY_BOUNDARY = "12:00"


def _mapping_value(value: Any, *, name: str) -> dict[str, Any]:
    if value is None or value == "":
        return {}
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError as exc:
            raise ValueError(f"{name} must be a mapping or a JSON object") from exc
    if not isinstance(value, Mapping):
        raise ValueError(f"{name} must be a mapping")
    return dict(value)


def _validated_timezone_name(value: Any, *, label: str) -> str:
    name = str(value or "").strip()
    if not name:
        raise ValueError(f"An IANA timezone is required for {label}")
    try:
        ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError(f"Invalid IANA timezone {name!r} for {label}") from exc
    return name


def normalize_site_timezones(value: Any = None) -> dict[str, str]:
    """Return the built-in plus configured site-code to IANA timezone map."""

    configured = _mapping_value(value, name="site_timezones")
    result = {key.upper(): zone for key, zone in DEFAULT_SITE_TIMEZONES.items()}
    seen: set[str] = set()
    for raw_site, raw_zone in configured.items():
        site = str(raw_site or "").strip().upper()
        if not site:
            raise ValueError("site_timezones contains an empty site code")
        if site in seen:
            raise ValueError(f"site_timezones contains duplicate case-insensitive site code {site!r}")
        seen.add(site)
        result[site] = _validated_timezone_name(raw_zone, label=f"site {site!r}")
    return dict(sorted(result.items()))


def parse_local_day_boundary(value: Any = None) -> time:
    """Parse a local wall-clock boundary such as ``12:00``."""

    if value is None or value == "":
        value = DEFAULT_LOCAL_DAY_BOUNDARY
    if isinstance(value, time):
        boundary = value
    elif isinstance(value, str):
        try:
            boundary = time.fromisoformat(value.strip())
        except ValueError as exc:
            raise ValueError(
                f"Invalid local_day_boundary {value!r}; expected HH:MM[:SS]"
            ) from exc
    else:
        raise ValueError("local_day_boundary must be a time or HH:MM[:SS] string")
    if boundary.tzinfo is not None:
        raise ValueError("local_day_boundary must be a timezone-naive local wall time")
    return boundary


def format_local_day_boundary(value: Any = None) -> str:
    boundary = parse_local_day_boundary(value)
    if boundary.microsecond:
        return boundary.isoformat(timespec="microseconds")
    if boundary.second:
        return boundary.isoformat(timespec="seconds")
    return boundary.isoformat(timespec="minutes")


def observing_time_config(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Extract shared observing-time settings and let field-archive settings override them."""

    shared = payload.get("observing_time")
    job = payload.get("field_archive")
    if not isinstance(job, Mapping):
        # Legacy job-config files are flat rather than nested under field_archive.
        job = payload
    result: dict[str, Any] = {}
    for section in (shared, job):
        if not isinstance(section, Mapping):
            continue
        site_map = next(
            (section[key] for key in ("site_timezones", "site_timezone_map") if key in section),
            None,
        )
        if site_map is not None:
            incoming = _mapping_value(site_map, name="site_timezones")
            previous = _mapping_value(result.get("site_timezones"), name="site_timezones")
            by_code = {str(key).strip().upper(): key for key in previous}
            for key, zone in incoming.items():
                normalized = str(key).strip().upper()
                if normalized in by_code:
                    previous.pop(by_code[normalized], None)
                previous[normalized] = zone
                by_code[normalized] = normalized
            result["site_timezones"] = previous
        boundary = next(
            (
                section[key]
                for key in ("local_day_boundary", "operational_day_boundary", "local_boundary")
                if key in section
            ),
            None,
        )
        if boundary is not None:
            result["local_day_boundary"] = boundary
        if "default_timezone" in section:
            result["default_timezone"] = section["default_timezone"]
    return result


@dataclass(frozen=True, slots=True)
class OperationalTimePolicy:
    """Resolved, fail-closed policy for mapping UTC timestamps to operational dates."""

    site_timezones: Mapping[str, str] | None = None
    default_timezone: str | None = None
    local_day_boundary: time | str = DEFAULT_LOCAL_DAY_BOUNDARY

    def __post_init__(self) -> None:
        object.__setattr__(self, "site_timezones", normalize_site_timezones(self.site_timezones))
        object.__setattr__(self, "local_day_boundary", parse_local_day_boundary(self.local_day_boundary))
        default = str(self.default_timezone).strip() if self.default_timezone is not None else ""
        object.__setattr__(
            self,
            "default_timezone",
            _validated_timezone_name(default, label="default_timezone") if default else None,
        )

    def timezone_for_site(self, site: str | None) -> str:
        site_code = str(site).strip().upper() if site is not None else ""
        if site_code:
            zone_name = (self.site_timezones or {}).get(site_code)
            if zone_name is not None:
                return zone_name
        if self.default_timezone is not None:
            return self.default_timezone
        label = repr(str(site).strip()) if site_code else "missing site"
        raise ValueError(
            f"No IANA timezone configured for {label}; configure site_timezones or supply "
            "--default-timezone explicitly"
        )

    def operational_date(self, value: datetime | str | None, *, site: str | None) -> date | None:
        """Return the local operational date; naive DATE-OBS values are interpreted as UTC."""

        zone = ZoneInfo(self.timezone_for_site(site))
        if value is None:
            return None
        utc_dt = _as_utc_datetime(value)
        local_dt = utc_dt.astimezone(zone)
        local_wall_time = local_dt.timetz().replace(tzinfo=None)
        result = local_dt.date()
        if local_wall_time < self.local_day_boundary:
            result -= timedelta(days=1)
        return result

    def to_dict(self) -> dict[str, Any]:
        return {
            "site_timezones": dict(self.site_timezones or {}),
            "default_timezone": self.default_timezone,
            "local_day_boundary": format_local_day_boundary(self.local_day_boundary),
            "semantics": "IANA site timezone; operational date changes at local boundary",
        }


def _as_utc_datetime(value: datetime | str) -> datetime:
    if isinstance(value, datetime):
        parsed = value
    else:
        raw = str(value).strip()
        normalized = raw[:-1] + "+00:00" if raw.endswith(("Z", "z")) else raw
        try:
            parsed = datetime.fromisoformat(normalized)
        except ValueError as exc:
            raise ValueError(f"Invalid DATE-OBS value {value!r}; expected an ISO datetime") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


def operational_date(
    value: datetime | str | None,
    *,
    site: str | None,
    site_timezones: Mapping[str, str] | None = None,
    default_timezone: str | None = None,
    local_day_boundary: time | str = DEFAULT_LOCAL_DAY_BOUNDARY,
) -> date | None:
    """Shared convenience function for UTC DATE-OBS to site-local operational date."""

    policy = OperationalTimePolicy(
        site_timezones=site_timezones,
        default_timezone=default_timezone,
        local_day_boundary=local_day_boundary,
    )
    return policy.operational_date(value, site=site)
