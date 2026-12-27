from __future__ import annotations

import tomllib
from datetime import UTC, date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from grandgousier.io.parsing import parse_datetime
from grandgousier.observing_time import (
    OperationalTimePolicy,
    observing_time_config,
    operational_date,
)


def test_kao_local_noon_boundary_and_iana_zone():
    assert ZoneInfo("Asia/Yekaterinburg").key == "Asia/Yekaterinburg"
    assert operational_date("2024-01-02T06:59:59Z", site="KAO") == date(2024, 1, 1)
    assert operational_date("2024-01-02T07:00:00Z", site="KAO") == date(2024, 1, 2)


def test_utc_midnight_frames_can_share_one_local_operational_date():
    first = operational_date("2024-01-02T22:30:00Z", site="KAO")
    second = operational_date("2024-01-03T06:30:00Z", site="KAO")
    assert first == second == date(2024, 1, 2)


def test_naive_robophot_date_obs_is_still_interpreted_as_utc():
    parsed = parse_datetime("2024-01-02T07:00:00")
    assert parsed == datetime(2024, 1, 2, 7, tzinfo=UTC)
    naive = datetime(2024, 1, 2, 7)
    assert operational_date(naive, site="KAO") == date(2024, 1, 2)
    assert naive.tzinfo is None


def test_unknown_or_missing_site_requires_explicit_default_timezone():
    with pytest.raises(ValueError, match="No IANA timezone configured.*OTHER"):
        operational_date("2024-01-02T07:00:00Z", site="OTHER")
    with pytest.raises(ValueError, match="No IANA timezone configured.*missing site"):
        operational_date("2024-01-02T07:00:00Z", site=None)
    with pytest.raises(ValueError, match="No IANA timezone configured.*missing site"):
        operational_date(None, site=None)
    assert operational_date(
        "2024-01-02T07:00:00Z", site="OTHER", default_timezone="UTC"
    ) == date(2024, 1, 1)


def test_invalid_zone_fails_closed_and_boundary_is_configurable():
    with pytest.raises(ValueError, match="Invalid IANA timezone"):
        OperationalTimePolicy(site_timezones={"OTHER": "Not/AZone"})
    policy = OperationalTimePolicy(
        site_timezones={"OTHER": "UTC"}, local_day_boundary="15:00"
    )
    assert policy.operational_date("2024-01-02T14:59:59Z", site="OTHER") == date(2024, 1, 1)
    assert policy.operational_date("2024-01-02T15:00:00Z", site="OTHER") == date(2024, 1, 2)


def test_app_and_field_archive_configure_site_timezones_and_boundary():
    policy = observing_time_config(
        {
            "observing_time": {
                "site_timezones": {"KAO": "Asia/Yekaterinburg", "NORTH": "Europe/Moscow"},
                "local_day_boundary": "11:30",
            },
            "field_archive": {
                "site_timezones": {"SOUTH": "Asia/Tashkent"},
                "local_day_boundary": "12:30",
                "default_timezone": "UTC",
            },
        }
    )
    resolved = OperationalTimePolicy(**policy)
    assert resolved.site_timezones["KAO"] == "Asia/Yekaterinburg"
    assert resolved.site_timezones["NORTH"] == "Europe/Moscow"
    assert resolved.site_timezones["SOUTH"] == "Asia/Tashkent"
    assert resolved.to_dict()["local_day_boundary"] == "12:30"
    assert resolved.default_timezone == "UTC"


def test_runtime_metadata_and_requirements_include_tzdata():
    root = Path(__file__).resolve().parents[1]
    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    assert any(dependency.lower().startswith("tzdata") for dependency in project["project"]["dependencies"])
    requirements = (root / "requirements.txt").read_text(encoding="utf-8").splitlines()
    assert any(line.strip().lower().startswith("tzdata") for line in requirements)
