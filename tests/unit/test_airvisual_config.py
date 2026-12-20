"""The air_quality config section loader and the location period table."""

import datetime
import os
import tempfile
from unittest.mock import patch

import pytest

from src.common.config import Config
from src.data_collection.airvisual_config import (
    LIST_KEYS,
    POSITIVE_INT_KEYS,
    SCALAR_KEYS,
    location_at,
    parse_utc,
    validate_air_quality_section,
)

UTC = datetime.timezone.utc


def _section(**override):
    section = {
        "day_start_local": "07:00",
        "day_end_local": "22:00",
        "day_interval_s": 120,
        "night_interval_s": 3000,
        "sweep_interval_s": 125,
        "phase_mode": "sweep",
        "poll_second": 20,
        "timestamp_offset_s": 20,
        "backoff_429_s": [900, 1800, 3600],
        "error_streak": 3,
        "error_wait_s": 600,
        "stale_alert_s": 600,
        "http_timeout_s": 20,
        "shared_dir": "/var/lib/redhouse-shared/airvisual_outdoor",
        "locations": [
            {"from_utc": "2025-11-01T00:00:00Z", "location": "main_entrance"},
            {"from_utc": "2025-12-31T07:00:00Z", "location": "indoor"},
            {"from_utc": "2026-01-19T07:00:00Z", "location": "main_entrance"},
            {"from_utc": "2026-11-22T11:39:00Z", "location": "air_intake"},
        ],
    }
    section.update(override)
    return section


def _locations():
    return validate_air_quality_section(_section())["locations"]


def test_a_complete_section_loads_with_its_periods_parsed():
    loaded = validate_air_quality_section(_section())
    assert loaded["poll_second"] == 20
    assert [p.location for p in loaded["locations"]] == [
        "main_entrance",
        "indoor",
        "main_entrance",
        "air_intake",
    ]
    assert loaded["locations"][1].from_utc == datetime.datetime(2025, 12, 31, 7, tzinfo=UTC)


@pytest.mark.parametrize("key", SCALAR_KEYS + LIST_KEYS)
def test_a_missing_key_raises_and_names_it(key):
    section = _section()
    del section[key]
    with pytest.raises(ValueError, match=f"air_quality.{key}"):
        validate_air_quality_section(section)


def test_a_relative_shared_dir_is_refused():
    with pytest.raises(ValueError, match="shared_dir.*absolute"):
        validate_air_quality_section(_section(shared_dir="airvisual_outdoor"))


def test_the_pi_path_and_a_native_absolute_path_are_both_accepted(tmp_path):
    for shared_dir in ("/var/lib/redhouse-shared/airvisual_outdoor", str(tmp_path)):
        section = validate_air_quality_section(_section(shared_dir=shared_dir))
        assert section["shared_dir"] == shared_dir


@pytest.mark.parametrize("key", POSITIVE_INT_KEYS)
@pytest.mark.parametrize("value", [0, -5, 1.5, "20", True, None])
def test_a_count_or_duration_must_be_a_positive_integer(key, value):
    with pytest.raises(ValueError, match=f"air_quality.{key}"):
        validate_air_quality_section(_section(**{key: value}))


@pytest.mark.parametrize("key", ["day_interval_s", "night_interval_s", "sweep_interval_s"])
def test_a_poll_interval_below_the_rate_limit_is_refused(key):
    with pytest.raises(ValueError, match=f"air_quality.{key}.*>= 120"):
        validate_air_quality_section(_section(**{key: 119}))
    validate_air_quality_section(_section(**{key: 120}))


@pytest.mark.parametrize("value", [-1, 120, 500, 1.5, "20", True])
def test_poll_second_must_be_an_integer_inside_the_day_interval(value):
    with pytest.raises(ValueError, match="air_quality.poll_second"):
        validate_air_quality_section(_section(poll_second=value))


def test_poll_second_may_be_zero_or_the_last_second_of_the_interval():
    validate_air_quality_section(_section(poll_second=0))
    validate_air_quality_section(_section(poll_second=119))


@pytest.mark.parametrize("key", ["day_start_local", "day_end_local"])
@pytest.mark.parametrize("value", ["25:00", "noon", "07:60", 700, None])
def test_a_day_boundary_must_be_a_clock_time(key, value):
    with pytest.raises(ValueError, match=f"air_quality.{key}.*HH:MM"):
        validate_air_quality_section(_section(**{key: value}))


@pytest.mark.parametrize("start,end", [("22:00", "07:00"), ("07:00", "07:00")])
def test_the_day_must_start_before_it_ends(start, end):
    with pytest.raises(ValueError, match="day_start_local must be before day_end_local"):
        validate_air_quality_section(_section(day_start_local=start, day_end_local=end))


@pytest.mark.parametrize("value", [[], "900", 900, [0], [900, -1], [900, "x"], [True]])
def test_the_429_back_off_must_be_a_non_empty_list_of_positive_integers(value):
    with pytest.raises(ValueError, match="air_quality.backoff_429_s"):
        validate_air_quality_section(_section(backoff_429_s=value))


def test_an_unknown_phase_mode_is_refused():
    with pytest.raises(ValueError, match="phase_mode"):
        validate_air_quality_section(_section(phase_mode="random"))


@pytest.mark.parametrize("value", [-1, 60, "20", True, 1.5])
def test_the_timestamp_offset_must_be_a_second_of_the_minute(value):
    with pytest.raises(ValueError, match="air_quality.timestamp_offset_s"):
        validate_air_quality_section(_section(timestamp_offset_s=value))


def test_the_timestamp_offset_may_be_zero_or_59():
    validate_air_quality_section(_section(timestamp_offset_s=0))
    validate_air_quality_section(_section(timestamp_offset_s=59))


def test_the_timestamp_phase_mode_is_accepted():
    assert (
        validate_air_quality_section(_section(phase_mode="timestamp"))["phase_mode"] == "timestamp"
    )


@pytest.mark.parametrize("key", ["day_interval_s", "night_interval_s"])
def test_the_timestamp_phase_mode_needs_whole_minute_intervals(key):
    with pytest.raises(ValueError, match=f"air_quality.{key} 3030 must be whole minutes"):
        validate_air_quality_section(_section(phase_mode="timestamp", **{key: 3030}))


def test_other_phase_modes_take_intervals_of_any_second():
    validate_air_quality_section(_section(phase_mode="fixed", night_interval_s=3030))


def test_an_unknown_location_name_is_refused():
    locations = [{"from_utc": "2025-11-01T00:00:00Z", "location": "garage"}]
    with pytest.raises(ValueError, match="unknown location 'garage'"):
        validate_air_quality_section(_section(locations=locations))


def test_periods_out_of_order_are_refused():
    locations = [
        {"from_utc": "2026-01-19T07:00:00Z", "location": "main_entrance"},
        {"from_utc": "2025-12-31T07:00:00Z", "location": "indoor"},
    ]
    with pytest.raises(ValueError, match="sorted by from_utc"):
        validate_air_quality_section(_section(locations=locations))


def test_two_periods_with_the_same_start_are_refused():
    locations = [
        {"from_utc": "2025-12-31T07:00:00Z", "location": "indoor"},
        {"from_utc": "2025-12-31T07:00:00Z", "location": "main_entrance"},
    ]
    with pytest.raises(ValueError, match="sorted by from_utc"):
        validate_air_quality_section(_section(locations=locations))


def test_a_period_without_a_start_is_refused():
    with pytest.raises(ValueError, match="entry 1 lacks 'from_utc'"):
        validate_air_quality_section(_section(locations=[{"location": "indoor"}]))


def test_an_empty_period_table_is_refused():
    with pytest.raises(ValueError, match="non-empty"):
        validate_air_quality_section(_section(locations=[]))


def test_a_period_start_with_an_offset_is_converted_to_utc():
    assert parse_utc("2025-12-31T09:00:00+02:00") == datetime.datetime(2025, 12, 31, 7, tzinfo=UTC)


def test_a_period_start_without_an_offset_is_refused():
    locations = [{"from_utc": "2025-11-01T00:00:00", "location": "indoor"}]
    with pytest.raises(ValueError, match="no UTC offset"):
        validate_air_quality_section(_section(locations=locations))


@pytest.mark.parametrize(
    "when,expected",
    [
        (datetime.datetime(2025, 11, 1, tzinfo=UTC), "main_entrance"),
        (datetime.datetime(2025, 12, 31, 6, 59, 59, tzinfo=UTC), "main_entrance"),
        (datetime.datetime(2025, 12, 31, 7, 0, tzinfo=UTC), "indoor"),
        (datetime.datetime(2026, 1, 19, 6, 59, tzinfo=UTC), "indoor"),
        (datetime.datetime(2026, 1, 19, 7, 0, tzinfo=UTC), "main_entrance"),
        (datetime.datetime(2026, 11, 22, 11, 38, tzinfo=UTC), "main_entrance"),
        (datetime.datetime(2026, 11, 22, 11, 39, tzinfo=UTC), "air_intake"),
        (datetime.datetime(2030, 1, 1, tzinfo=UTC), "air_intake"),
    ],
)
def test_location_at_a_period_start_belongs_to_the_new_period(when, expected):
    assert location_at(when, _locations()) == expected


def test_location_at_takes_epoch_seconds_and_other_offsets():
    locations = _locations()
    boundary = datetime.datetime(2025, 12, 31, 7, 0, tzinfo=UTC)
    assert location_at(boundary.timestamp(), locations) == "indoor"
    assert location_at(boundary.timestamp() - 1, locations) == "main_entrance"
    helsinki_9 = datetime.timezone(datetime.timedelta(hours=2))
    assert location_at(datetime.datetime(2025, 12, 31, 8, 59, tzinfo=helsinki_9), locations) == (
        "main_entrance"
    )


def test_location_at_before_the_first_period_raises():
    with pytest.raises(ValueError, match="before the first location period"):
        location_at(datetime.datetime(2025, 10, 31, 23, 59, tzinfo=UTC), _locations())


def test_location_at_refuses_a_naive_datetime():
    with pytest.raises(ValueError, match="aware"):
        location_at(datetime.datetime(2026, 1, 1), _locations())


def _config_from(yaml_text):
    handle = tempfile.NamedTemporaryFile(mode="w", suffix=".yaml", delete=False)
    handle.write(yaml_text)
    handle.close()
    try:
        with patch("src.common.config.load_dotenv"):
            return Config(config_path=handle.name)
    finally:
        os.unlink(handle.name)


def test_config_air_quality_section_is_the_yaml_section():
    config = _config_from("air_quality:\n  poll_second: 20\n")
    assert config.air_quality_section == {"poll_second": 20}


def test_config_air_quality_section_is_required():
    with pytest.raises(ValueError, match="air_quality"):
        _ = _config_from("logging: {level: INFO}\n").air_quality_section


def test_the_device_url_is_required_only_when_asked_for():
    config = _config_from("logging: {level: INFO}\n")
    with patch.dict(os.environ, {}, clear=True):
        with pytest.raises(ValueError, match="AIRVISUAL_OUTDOOR_DEVICE_API"):
            _ = config.airvisual_outdoor_device_api
    with patch.dict(os.environ, {"AIRVISUAL_OUTDOOR_DEVICE_API": "https://example.invalid/x"}):
        assert config.airvisual_outdoor_device_api == "https://example.invalid/x"


def test_the_air_quality_bucket_is_required_and_read_from_env():
    config = _config_from("logging: {level: INFO}\n")
    with patch.dict(os.environ, {}, clear=True):
        with pytest.raises(ValueError, match="INFLUXDB_BUCKET_AIR_QUALITY"):
            _ = config.influxdb_bucket_air_quality
    with patch.dict(os.environ, {"INFLUXDB_BUCKET_AIR_QUALITY": "air_quality_test"}):
        assert config.influxdb_bucket_air_quality == "air_quality_test"
