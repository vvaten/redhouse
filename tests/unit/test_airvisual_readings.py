"""Tests for the IQAir device reply: readings, points and headers."""

import copy
import datetime
import json
import logging
from pathlib import Path

import pytest

from src.data_collection.airvisual_config import parse_locations
from src.data_collection.airvisual_readings import (
    ParseError,
    parse_headers,
    parse_response,
    poll_point,
    readings_to_points,
)

FIXTURES = Path(__file__).parent / "fixtures" / "airvisual"
UTC = datetime.timezone.utc
LOCATIONS = parse_locations(
    [
        {"from_utc": "2025-11-01T00:00:00Z", "location": "main_entrance"},
        {"from_utc": "2026-11-28T09:00:00Z", "location": "air_intake"},
    ]
)
NEWEST_FIELDS = {
    "pm1": 8.0,
    "pm25": 10.0,
    "pm10": 15.0,
    "aqi_us": 53.0,
    "aqi_cn": 14.0,
    "temp_c": -5.3,
    "humidity": 81.0,
    "pressure_pa": 103901.0,
    "stamp_s": 49.0,
}


def load_body(number=1):
    return json.loads((FIXTURES / f"device_{number}.json").read_text(encoding="utf-8"))


def load_headers(number=1):
    lines = (FIXTURES / f"device_{number}_headers.txt").read_text(encoding="utf-8").splitlines()
    return dict(line.split(": ", 1) for line in lines)


def body_with(reading):
    return {"historical": {"instant": [reading]}}


def reading(**changes):
    base = copy.deepcopy(load_body()["historical"]["instant"][0])
    base.update(changes)
    return {key: value for key, value in base.items() if value != "DROP"}


class TestParse:
    def test_a_recorded_reply_gives_60_readings_oldest_first(self):
        readings = parse_response(load_body())
        assert len(readings) == 60
        assert [r.ts for r in readings] == sorted(r.ts for r in readings)
        assert readings[-1].ts == datetime.datetime(2026, 11, 28, 9, 22, 49, tzinfo=UTC)
        assert readings[0].ts == datetime.datetime(2026, 11, 28, 8, 23, 49, tzinfo=UTC)

    def test_the_fields_come_from_the_nested_and_the_plain_keys(self):
        newest = parse_response(load_body())[-1]
        assert dict(newest.fields) == NEWEST_FIELDS

    def test_the_time_key_is_the_stamp_floored_to_the_minute(self):
        newest = parse_response(load_body())[-1]
        assert newest.minute == datetime.datetime(2026, 11, 28, 9, 22, 0, tzinfo=UTC)
        assert newest.fields["stamp_s"] == 49.0

    def test_a_stamp_in_another_offset_is_floored_in_utc(self):
        body = body_with(reading(ts="2026-11-28T11:22:49+02:00"))
        assert parse_response(body)[0].minute == datetime.datetime(2026, 11, 28, 9, 22, tzinfo=UTC)

    def test_pm1_may_be_an_object_as_in_the_current_block(self):
        body = body_with(reading(pm1={"conc": 8, "aqius": 44, "aqicn": 11}))
        assert parse_response(body)[0].fields["pm1"] == 8.0

    @pytest.mark.parametrize("missing", ["ts", "pm25"])
    def test_a_reading_without_ts_or_pm25_rejects_the_call(self, missing):
        body = load_body()
        del body["historical"]["instant"][5][missing]
        with pytest.raises(ParseError):
            parse_response(body)

    def test_a_null_pm25_concentration_rejects_the_call(self):
        pm25 = {"aqius": 53, "aqicn": 14, "conc": None}
        with pytest.raises(ParseError):
            parse_response(body_with(reading(pm25=pm25)))

    @pytest.mark.parametrize(
        "body",
        [
            [],
            {},
            {"historical": {}},
            {"historical": {"instant": []}},
            {"historical": {"instant": "x"}},
            {"historical": {"instant": [1]}},
        ],
    )
    def test_a_reply_with_no_readings_is_rejected(self, body):
        with pytest.raises(ParseError):
            parse_response(body)

    @pytest.mark.parametrize("ts", ["yesterday", "2026-11-28T09:22:49", 5])
    def test_a_bad_stamp_is_rejected(self, ts):
        with pytest.raises(ParseError):
            parse_response(body_with(reading(ts=ts)))

    def test_a_text_value_is_rejected_not_stored(self):
        with pytest.raises(ParseError):
            parse_response(body_with(reading(hm="81")))

    @pytest.mark.parametrize(
        "change, gone",
        [
            ({"hm": None}, "humidity"),
            ({"tp": None}, "temp_c"),
            ({"pr": None}, "pressure_pa"),
            ({"pm1": None}, "pm1"),
            ({"pm10": {"aqius": 14, "aqicn": 15, "conc": None}}, "pm10"),
            ({"pm25": {"aqius": None, "aqicn": 14, "conc": 10}}, "aqi_us"),
            ({"hm": "DROP"}, "humidity"),
        ],
    )
    def test_a_null_field_is_left_out_with_a_warning(self, change, gone, caplog):
        with caplog.at_level(logging.WARNING):
            parsed = parse_response(body_with(reading(**change)))
        fields = dict(parsed[0].fields)
        assert gone not in fields
        assert fields == {k: v for k, v in NEWEST_FIELDS.items() if k != gone}
        assert gone in caplog.text

    def test_two_stamps_in_one_minute_keep_the_later_one(self):
        body = load_body()
        extra = copy.deepcopy(body["historical"]["instant"][0])
        extra["ts"] = "2026-11-28T09:22:51.000Z"
        extra["pm25"]["conc"] = 99
        body["historical"]["instant"].append(extra)
        readings = parse_response(body)
        assert len(readings) == 60
        assert readings[-1].fields["pm25"] == 99.0


class TestPoints:
    def test_a_call_gives_60_points_with_tags_and_the_minute_as_time(self):
        points = readings_to_points(parse_response(load_body()), LOCATIONS)
        assert len(points) == 60
        assert points[-1].to_line_protocol() == (
            "airvisual_outdoor,device=outdoor,location=air_intake "
            "aqi_cn=14,aqi_us=53,humidity=81,pm1=8,pm10=15,pm25=10,pressure_pa=103901,"
            "stamp_s=49,temp_c=-5.3 1795857720"
        )

    def test_the_location_follows_the_period_table_by_the_minute(self):
        points = readings_to_points(parse_response(load_body()), LOCATIONS)
        by_location = {"main_entrance": 0, "air_intake": 0}
        for point in points:
            line = point.to_line_protocol()
            minute = datetime.datetime.fromtimestamp(int(line.rsplit(" ", 1)[1]), UTC)
            expected = "main_entrance" if minute.hour == 8 else "air_intake"
            assert f"location={expected} " in line
            by_location[expected] += 1
        # Readings 08:23 to 08:59 are before the period that starts at 09:00 UTC
        assert by_location == {"main_entrance": 37, "air_intake": 23}

    def test_the_same_reply_gives_the_same_points(self):
        first = readings_to_points(parse_response(load_body()), LOCATIONS)
        second = readings_to_points(parse_response(load_body()), LOCATIONS)
        assert [p.to_line_protocol() for p in first] == [p.to_line_protocol() for p in second]

    def test_overlapping_replies_agree_on_the_minutes_they_share(self):
        first = {
            p.to_line_protocol()
            for p in readings_to_points(parse_response(load_body(1)), LOCATIONS)
        }
        second = {
            p.to_line_protocol()
            for p in readings_to_points(parse_response(load_body(2)), LOCATIONS)
        }
        # Minutes of the first reply that the second also holds are the same lines
        shared_times = {line.rsplit(" ", 1)[1] for line in first} & {
            line.rsplit(" ", 1)[1] for line in second
        }
        assert len(shared_times) >= 50
        assert {line for line in first if line.rsplit(" ", 1)[1] in shared_times} == {
            line for line in second if line.rsplit(" ", 1)[1] in shared_times
        }

    def test_the_poll_point_carries_the_phase_mode_and_typed_fields(self):
        point = poll_point(
            "sweep", 1795857800.25, {"http_status": 200, "fetch_ms": 120, "cadence": 0}
        )
        assert point.to_line_protocol() == (
            "airvisual_poll,phase_mode=sweep cadence=0i,fetch_ms=120,http_status=200i "
            "1795857800250"
        )


class TestHeaders:
    @pytest.mark.parametrize("number, remaining", [(1, 29), (2, 28), (3, 27)])
    def test_the_recorded_headers_are_read(self, number, remaining):
        headers = parse_headers(load_headers(number))
        assert (headers.limit, headers.remaining) == (30, remaining)
        assert headers.retry_after_s is None

    def test_the_server_date_is_read_as_utc(self):
        headers = parse_headers(load_headers(1))
        assert headers.date_s == datetime.datetime(2026, 11, 28, 9, 23, 39, tzinfo=UTC).timestamp()

    def test_names_match_in_any_case_and_retry_after_is_seconds(self):
        headers = parse_headers({"retry-after": "120", "X-RATELIMIT-REMAINING": "0"})
        assert (headers.retry_after_s, headers.remaining, headers.limit) == (120.0, 0, None)

    def test_a_garbage_value_is_none_with_a_warning(self, caplog):
        with caplog.at_level(logging.WARNING):
            headers = parse_headers({"X-RateLimit-Remaining": "many", "Date": "never"})
        assert (headers.remaining, headers.date_s) == (None, None)
        assert "X-RateLimit-Remaining" in caplog.text and "Date" in caplog.text


@pytest.mark.parametrize("value", ["inf", "nan", "-5"])
def test_a_retry_after_that_is_not_a_finite_number_of_zero_or_more_is_none(value, caplog):
    with caplog.at_level(logging.WARNING):
        assert parse_headers({"Retry-After": value}).retry_after_s is None
    assert "Retry-After" in caplog.text
