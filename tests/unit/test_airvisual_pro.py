"""The AirVisual Pro logger: rows, the tail across rotations, the poll loop and the
Samba layer. A fake share holds the files and a fake monotonic clock drives the loop:
no test sleeps, and none reaches the network or InfluxDB."""

import dataclasses
import itertools
import logging
import os
import re
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from src.common.config import Config
from src.common.control_lock import control_lock
from src.data_collection import airvisual_pro as pro
from src.data_collection import airvisual_pro_rows as rows
from src.data_collection import airvisual_pro_tail as tail
from src.data_collection.airvisual_pro import Io, ProLogger
from src.data_collection.airvisual_pro_tail import Position, ShareError, SmbShare, Tail

HEADER = (
    "Date;Time;Timestamp;PM2_5(ug/m3);AQI(US);AQI(CN);PM10(ug/m3);PM1(ug/m3);"
    "Outdoor AQI(US);Outdoor AQI(CN);Temperature(C);Temperature(F);Humidity(%RH);CO2(ppm)\n"
)
SHORT_HEADER = "Date;Time;Timestamp;PM2_5(ug/m3);PM10(ug/m3);PM1(ug/m3);Temperature(C);CO2(ppm)\n"
START_S = 1796083203
MAX_BATCHES = 1000
CURRENT = "202612_AirVisual_values.txt"
NEXT_MONTH = "202701_AirVisual_values.txt"
# Not a real password; every log line and error is searched for it
PASSWORD = "hunter2-secret-pw"
USER = "smb-user-xyzzy"
SECTION = {
    "host": "192.168.1.11",
    "share": "airvisual",
    "location": "office",
    "poll_interval_s": 60,
    "stale_alert_s": 600,
    "connection_timeout_s": 20,
    "state_file": "data/airvisual_pro_state.json",
    "lock_file": "data/airvisual_pro.lock",
}


def row_line(offset_s, pm25=1.5):
    """A data line of the live format; `offset_s` counts from START_S."""
    return f"2026/12/01;00:00:03;{START_S + offset_s};{pm25};4;5;2.5;1.0;55;16;20.6;69.1;34;428;\n"


def lines(*offsets):
    return "".join(row_line(offset) for offset in offsets)


def timestamps(batches):
    return [row.timestamp_s - START_S for batch in batches for row in batch.rows]


class FakeShare:
    """Files by path below the share: `name` in the root, `archiveN/name` in an archive."""

    def __init__(self, files=None):
        self.files = {path: data.encode() for path, data in (files or {}).items()}
        self.failure = None
        self.reads = []

    def set(self, path, text):
        self.files[path] = text.encode()

    def append(self, path, text):
        self.files[path] += text.encode()

    def move_to_archive(self, name, archive="archive7"):
        self.files[f"{archive}/{name}"] = self.files.pop(name)

    def check(self):
        if self.failure is not None:
            raise self.failure

    def list_root(self):
        self.check()
        return {
            path: len(data)
            for path, data in self.files.items()
            if "/" not in path and tail.VALUES_FILE.match(path)
        }

    def find_archive(self, name):
        self.check()
        found = sorted(
            (int(path.split("/")[0][len("archive") :]), path)
            for path in self.files
            if path.endswith("/" + name)
        )
        return found[-1][1] if found else None

    def size(self, path):
        self.check()
        return len(self.files[path])

    def read(self, path, offset, length):
        self.check()
        self.reads.append((path, offset, length))
        return self.files[path][offset : offset + length]


def read_all(share, position):
    """The batches of one `Tail.batches` call and the last position."""
    # A loop that never ends fails here instead of hanging the run
    batches = list(itertools.islice(Tail(share).batches(position), MAX_BATCHES))
    assert len(batches) < MAX_BATCHES, "the tail does not end"
    return batches, (batches[-1].position if batches else position)


class TestRows:
    def test_a_row_maps_its_columns_to_float_fields(self):
        row = rows.parse_row(row_line(0).rstrip(), rows.STANDARD_COLUMNS)
        assert row.timestamp_s == START_S
        assert row.fields == {
            "pm25": 1.5,
            "aqi_us": 4.0,
            "aqi_cn": 5.0,
            "pm10": 2.5,
            "pm1": 1.0,
            "outdoor_aqi_us": 55.0,
            "outdoor_aqi_cn": 16.0,
            "temp_c": 20.6,
            "humidity": 34.0,
            "co2": 428.0,
        }

    def test_an_empty_cell_leaves_its_field_out(self):
        line = f"2025/09/01;00:00:06;{START_S};;;;;;11;3;;;;;\n"
        row = rows.parse_row(line, rows.STANDARD_COLUMNS)
        assert row.fields == {"outdoor_aqi_us": 11.0, "outdoor_aqi_cn": 3.0}

    def test_a_row_with_no_value_is_none(self):
        assert (
            rows.parse_row(f"2025/09/01;00:00:06;{START_S};;;;;;;;;;;;\n", rows.STANDARD_COLUMNS)
            is None
        )

    def test_a_short_restored_row_parses_with_its_own_header(self):
        columns = rows.parse_header(SHORT_HEADER)
        row = rows.parse_row(f"8/20/2025;00:00:00;{START_S};0.5;1.5;2.5;23.0;503;\n", columns)
        assert row.fields == {"pm25": 0.5, "pm10": 1.5, "pm1": 2.5, "temp_c": 23.0, "co2": 503.0}

    @pytest.mark.parametrize(
        "line",
        [
            "2026/12/01;00:00:03;abc;1.5;4;5;2.5;1.0;55;16;20.6;69.1;34;428;",
            f"2026/12/01;00:00:03;{rows.MIN_TIMESTAMP_S - 1};1.5;4;5;2.5;1.0;55;16;20.6;69.1;34;428;",
            f"2026/12/01;00:00:03;{rows.MAX_TIMESTAMP_S};1.5;4;5;2.5;1.0;55;16;20.6;69.1;34;428;",
            f"2026/12/01;00:00:03;{START_S};x;4;5;2.5;1.0;55;16;20.6;69.1;34;428;",
            f"2026/12/01;00:00:03;{START_S};nan;4;5;2.5;1.0;55;16;20.6;69.1;34;428;",
            f"2026/12/01;00:00:03;{START_S};1.5;4;5",
        ],
        ids=[
            "timestamp",
            "before 2023",
            "after 2099",
            "not a number",
            "not finite",
            "too few cells",
        ],
    )
    def test_a_bad_row_raises(self, line):
        with pytest.raises(rows.RowError):
            rows.parse_row(line, rows.STANDARD_COLUMNS)

    def test_a_header_without_a_timestamp_column_raises(self):
        with pytest.raises(rows.RowError):
            rows.parse_header("Date;Time;PM2_5(ug/m3)\n")

    def test_the_point_has_the_tags_and_the_second_as_time(self):
        point = rows.make_point(START_S, {"pm25": 1.5, "co2": 428.0}, "office")
        assert point.to_line_protocol() == (
            f"airvisual_pro,device=pro,location=office co2=428,pm25=1.5 {START_S}"
        )

    def test_the_point_is_written_with_second_precision(self):
        """A wrong precision puts the row a factor of 10^9 off in time."""
        point = rows.make_point(START_S, {"pm25": 1.5}, "office")
        assert point.write_precision == "s"

    def test_an_integer_value_is_written_as_a_float(self):
        line = rows.make_point(START_S, {"humidity": 34}, "office").to_line_protocol()
        assert "humidity=34 " in line and "34i" not in line


class TestTail:
    def test_a_partial_last_line_waits_for_its_end(self):
        share = FakeShare({CURRENT: HEADER + lines(0, 10) + row_line(20)[:30]})
        batches, position = read_all(share, Position(CURRENT, 0))
        assert timestamps(batches) == [0, 10]
        assert position.offset == len((HEADER + lines(0, 10)).encode())
        share.append(CURRENT, row_line(20)[30:] + lines(30))
        batches, position = read_all(share, position)
        assert timestamps(batches) == [20, 30]
        assert position.offset == len(share.files[CURRENT])

    def test_the_header_is_not_a_row(self):
        share = FakeShare({CURRENT: HEADER + lines(0)})
        batches, _ = read_all(share, Position(CURRENT, 0))
        assert timestamps(batches) == [0]
        assert batches[0].bad_rows == 0

    def test_a_restart_reads_only_after_the_saved_offset(self):
        text = HEADER + lines(0, 10, 20)
        share = FakeShare({CURRENT: text})
        saved = Position(CURRENT, len((HEADER + lines(0, 10)).encode()))
        batches, position = read_all(share, saved)
        assert timestamps(batches) == [20]
        assert position.offset == len(text.encode())

    def test_nothing_new_yields_nothing_and_keeps_the_position(self):
        share = FakeShare({CURRENT: HEADER + lines(0)})
        position = Position(CURRENT, len(share.files[CURRENT]))
        batches, kept = read_all(share, position)
        assert batches == [] and kept == position

    def test_a_chunk_ends_at_a_line_and_no_row_is_lost_or_repeated(self):
        offsets = list(range(0, 400, 10))
        share = FakeShare({CURRENT: HEADER + lines(*offsets)})
        with patch.object(tail, "CHUNK_BYTES", 500):
            batches, position = read_all(share, Position(CURRENT, 0))
        assert len(batches) > 3
        assert timestamps(batches) == offsets
        starts = [0] + [batch.position.offset for batch in batches]
        assert starts == sorted(set(starts))
        assert position.offset == len(share.files[CURRENT])

    def test_a_line_longer_than_a_chunk_is_an_error(self):
        share = FakeShare({CURRENT: "x" * 1000})
        with patch.object(tail, "CHUNK_BYTES", 100):
            with pytest.raises(ShareError, match="line over"):
                list(Tail(share).batches(Position(CURRENT, 0)))

    def test_a_bad_row_is_skipped_and_counted(self):
        share = FakeShare({CURRENT: HEADER + lines(0) + "garbage;;\n" + lines(10)})
        batches, _ = read_all(share, Position(CURRENT, 0))
        assert timestamps(batches) == [0, 10]
        assert sum(batch.bad_rows for batch in batches) == 1

    def test_a_clock_change_moves_the_file_and_starts_a_new_one_of_the_same_name(self):
        old = HEADER + lines(0, 10, 20)
        share = FakeShare({CURRENT: old})
        _, position = read_all(share, Position(CURRENT, 0))
        # Two rows land, then the Pro moves the file and starts a new one
        share.append(CURRENT, lines(30, 40))
        share.move_to_archive(CURRENT)
        share.set(CURRENT, HEADER + lines(50))
        batches, position = read_all(share, position)
        assert timestamps(batches) == [30, 40, 50]
        assert position == Position(CURRENT, len(share.files[CURRENT]))

    def test_a_new_file_shorter_than_the_old_offset_is_read_from_its_start(self):
        share = FakeShare({CURRENT: HEADER + lines(0, 10, 20, 30, 40, 50, 60)})
        _, position = read_all(share, Position(CURRENT, 0))
        share.move_to_archive(CURRENT)
        share.set(CURRENT, HEADER + lines(70))
        batches, _ = read_all(share, position)
        assert timestamps(batches) == [70]

    def test_a_vanished_file_is_finished_from_its_archive_and_not_read_twice(self):
        share = FakeShare({CURRENT: HEADER + lines(0, 10)})
        _, position = read_all(share, Position(CURRENT, 0))
        share.append(CURRENT, lines(20))
        share.move_to_archive(CURRENT)
        batches, position = read_all(share, position)
        assert timestamps(batches) == [20]
        assert position == Position(CURRENT, len(share.files["archive7/" + CURRENT]))
        # The new file is not there yet: nothing is read again
        batches, again = read_all(share, position)
        assert batches == [] and again == position
        # It appears: read from its start
        share.set(CURRENT, HEADER + lines(30))
        batches, position = read_all(share, position)
        assert timestamps(batches) == [30]
        assert position == Position(CURRENT, len(share.files[CURRENT]))

    def test_the_newest_archive_holds_the_copy_that_is_finished(self):
        share = FakeShare(
            {
                "archive6/" + CURRENT: HEADER + lines(500, 510),
                CURRENT: HEADER + lines(0, 10),
            }
        )
        _, position = read_all(share, Position(CURRENT, 0))
        share.append(CURRENT, lines(20))
        share.move_to_archive(CURRENT, "archive7")
        share.set(CURRENT, HEADER + lines(30))
        batches, _ = read_all(share, position)
        assert timestamps(batches) == [20, 30]

    def test_a_month_change_finishes_the_old_file_and_starts_the_new_one(self):
        share = FakeShare({CURRENT: HEADER + lines(0, 10)})
        _, position = read_all(share, Position(CURRENT, 0))
        share.append(CURRENT, lines(20))
        share.set(NEXT_MONTH, HEADER + lines(30))
        batches, position = read_all(share, position)
        assert timestamps(batches) == [20, 30]
        assert position == Position(NEXT_MONTH, len(share.files[NEXT_MONTH]))

    def test_two_months_of_downtime_are_read_in_order(self):
        share = FakeShare({CURRENT: HEADER + lines(0, 10)})
        _, position = read_all(share, Position(CURRENT, 0))
        share.append(CURRENT, lines(20))
        share.set(NEXT_MONTH, HEADER + lines(30))
        share.set("202702_AirVisual_values.txt", HEADER + lines(40))
        batches, position = read_all(share, position)
        assert timestamps(batches) == [20, 30, 40]
        assert position.file == "202702_AirVisual_values.txt"

    def test_a_partial_line_at_the_end_of_a_finished_month_is_dropped_with_a_warning(self, caplog):
        share = FakeShare({CURRENT: HEADER + lines(0) + row_line(10)[:20]})
        share.set(NEXT_MONTH, HEADER + lines(30))
        with caplog.at_level(logging.WARNING):
            batches, position = read_all(share, Position(CURRENT, 0))
        assert timestamps(batches) == [0, 30]
        assert position.file == NEXT_MONTH
        assert "partial line" in caplog.text

    def test_a_vanished_file_with_no_archive_warns_once_and_goes_on_to_the_new_file(self, caplog):
        share = FakeShare({NEXT_MONTH: HEADER + lines(30)})
        reader = Tail(share)
        with caplog.at_level(logging.WARNING):
            first = list(reader.batches(Position(CURRENT, 500)))
            second = list(reader.batches(Position(CURRENT, 500)))
        assert timestamps(first) == [30] and timestamps(second) == [30]
        assert caplog.text.count("no archive holds it") == 1

    def test_the_first_position_is_the_start_of_the_newest_file(self):
        share = FakeShare({CURRENT: HEADER, NEXT_MONTH: HEADER, "._202301_x": "junk"})
        assert Tail(share).first_position() == Position(NEXT_MONTH, 0)

    def test_a_share_without_a_values_file_has_no_first_position(self):
        assert Tail(FakeShare({"history.txt": "{}"})).first_position() is None


class FakeEntry:
    def __init__(self, name, size=0, is_dir=False):
        self.name = name
        self._size = size
        self._is_dir = is_dir

    def is_dir(self):
        return self._is_dir

    def stat(self):
        return SimpleNamespace(st_size=self._size)


class FakeSmb:
    """The part of smbclient that SmbShare uses, over a dict of paths."""

    def __init__(self, files):
        self.files = files
        self.registered = []
        self.register_error = None
        self.read_limit = None

    def register_session(self, host, **kwargs):
        if self.register_error is not None:
            raise self.register_error
        self.registered.append((host, kwargs))

    def reset_connection_cache(self):
        pass

    def scandir(self, path):
        base = path.rstrip("\\")
        prefix = base.split("\\airvisual", 1)[1].lstrip("\\")
        entries = {}
        for name, data in self.files.items():
            if prefix and not name.startswith(prefix + "/"):
                continue
            rest = name[len(prefix) + 1 :] if prefix else name
            head, _, more = rest.partition("/")
            entries[head] = FakeEntry(head, len(data), is_dir=bool(more))
        return list(entries.values())

    def stat(self, path):
        return SimpleNamespace(st_size=len(self.files[self._key(path)]))

    @staticmethod
    def _key(path):
        return path.split("\\airvisual\\", 1)[1].replace("\\", "/")

    def open_file(self, path, mode, buffering):
        data = self.files[self._key(path)]
        limit = self.read_limit

        class Handle:
            def __init__(self):
                self.position = 0

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def seek(self, offset):
                self.position = offset

            def read(self, length):
                step = length if limit is None else min(limit, length)
                piece = data[self.position : self.position + step]
                self.position += len(piece)
                return piece

        return Handle()


def smb_share(smb):
    with patch.object(tail, "smbclient", smb):
        share = SmbShare("192.168.1.11", "airvisual", USER, PASSWORD, 20)
    return share


class TestSmbShare:
    FILES = {
        CURRENT: b"abc\n",
        "202611_AirVisual_values.txt": b"old\n",
        "._202309_AirVisual_values.txt": b"apple",
        "corrupt_202510_AirVisual_values.txt": b"x",
        "history.txt": b"{}",
        "archive6/" + CURRENT: b"first\n",
        "archive7/" + CURRENT: b"second\n",
        "archive7/history.txt": b"{}",
    }

    def run(self, call, smb=None):
        smb = smb or FakeSmb(dict(self.FILES))
        with patch.object(tail, "smbclient", smb):
            return call(SmbShare("192.168.1.11", "airvisual", USER, PASSWORD, 20)), smb

    def test_the_root_listing_holds_only_values_files(self):
        result, _ = self.run(lambda share: share.list_root())
        assert result == {CURRENT: 4, "202611_AirVisual_values.txt": 4}

    def test_the_newest_archive_with_the_file_is_found(self):
        result, _ = self.run(lambda share: share.find_archive(CURRENT))
        assert result == "archive7/" + CURRENT

    def test_a_file_in_no_archive_is_none(self):
        result, _ = self.run(lambda share: share.find_archive("202001_AirVisual_values.txt"))
        assert result is None

    def test_a_read_that_returns_less_than_asked_is_repeated(self):
        smb = FakeSmb({CURRENT: b"0123456789"})
        smb.read_limit = 3
        result, _ = self.run(lambda share: share.read(CURRENT, 2, 6), smb)
        assert result == b"234567"

    def test_a_read_stops_at_the_end_of_the_file(self):
        result, _ = self.run(lambda share: share.read(CURRENT, 2, 100))
        assert result == b"c\n"

    def test_the_session_is_made_once_with_the_login_and_the_timeout(self):
        def twice(share):
            share.list_root()
            share.list_root()

        _, smb = self.run(twice)
        assert len(smb.registered) == 1
        host, kwargs = smb.registered[0]
        assert host == "192.168.1.11"
        assert kwargs["username"] == USER and kwargs["password"] == PASSWORD
        assert kwargs["connection_timeout"] == 20

    def test_a_failed_call_raises_share_error_and_the_next_call_makes_a_new_session(self):
        smb = FakeSmb(dict(self.FILES))
        with patch.object(tail, "smbclient", smb):
            share = SmbShare("192.168.1.11", "airvisual", USER, PASSWORD, 20)
            share.list_root()
            smb.files = None  # scandir now fails
            with pytest.raises(ShareError):
                share.list_root()
            smb.files = dict(self.FILES)
            share.list_root()
        assert len(smb.registered) == 2

    def test_the_password_is_in_no_error_and_no_log(self, caplog):
        smb = FakeSmb(dict(self.FILES))
        smb.register_error = ConnectionError(f"logon failed for {USER} with {PASSWORD}")
        with patch.object(tail, "smbclient", smb):
            share = SmbShare("192.168.1.11", "airvisual", USER, PASSWORD, 20)
            with caplog.at_level(logging.DEBUG):
                with pytest.raises(ShareError) as caught:
                    share.list_root()
                logger = ProLogger(SECTION, None, Probe(Tail(share)).io)
                assert logger.cycle() is False
        assert PASSWORD not in str(caught.value) and PASSWORD not in repr(caught.value)
        assert caught.value.__cause__ is None and caught.value.__suppress_context__
        assert PASSWORD not in caplog.text and USER not in caplog.text
        assert "ConnectionError" in str(caught.value)


class Clock:
    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class Probe:
    """An Io of fakes. The writes, the saved states, the mails and the sleeps are kept."""

    def __init__(self, reader, clock=None, **overrides):
        self.clock = clock or Clock()
        self.written, self.saved, self.mails, self.sleeps = [], [], [], []
        self.io = dataclasses.replace(
            Io(
                tail=reader,
                write_points=self.written.append,
                save_state=self.saved.append,
                mail=self.mail,
                monotonic=self.clock,
                sleep=self.sleeps.append,
            ),
            **overrides,
        )

    def mail(self, subject, body):
        self.mails.append((self.clock.now, subject, body))
        return True


class TestLogger:
    def logger(self, files, position=None, clock=None, **overrides):
        share = FakeShare(files)
        probe = Probe(Tail(share), clock, **overrides)
        return ProLogger(SECTION, position, probe.io), share, probe

    def test_a_poll_writes_the_rows_then_saves_the_position(self):
        text = HEADER + lines(0, 10)
        logger, _, probe = self.logger({CURRENT: text})
        assert logger.cycle() is True
        assert [len(batch) for batch in probe.written] == [2]
        assert (
            probe.written[0][0]
            .to_line_protocol()
            .startswith("airvisual_pro,device=pro,location=office ")
        )
        assert probe.saved == [{"file": CURRENT, "offset": len(text.encode())}]

    def test_the_next_poll_writes_only_the_new_rows(self):
        logger, share, probe = self.logger({CURRENT: HEADER + lines(0)})
        logger.cycle()
        share.append(CURRENT, lines(10, 20))
        logger.cycle()
        assert [len(batch) for batch in probe.written] == [1, 2]

    def test_a_failed_write_keeps_the_position_and_the_rows_are_written_again(self):
        text = HEADER + lines(0, 10)
        attempts = []

        def flaky(points):
            attempts.append(points)
            if len(attempts) == 1:
                raise OSError("influx down")

        logger, _, probe = self.logger({CURRENT: text}, write_points=flaky)
        assert logger.cycle() is False
        assert probe.saved == [] and logger.position is None
        assert logger.cycle() is True
        assert len(attempts) == 2 and len(attempts[1]) == 2
        assert [p.to_line_protocol() for p in attempts[0]] == [
            p.to_line_protocol() for p in attempts[1]
        ]
        assert probe.saved == [{"file": CURRENT, "offset": len(text.encode())}]

    def test_a_failed_state_save_does_not_stop_the_logger(self, caplog):
        def broken(state):
            raise OSError("disk full")

        logger, share, probe = self.logger({CURRENT: HEADER + lines(0)}, save_state=broken)
        with caplog.at_level(logging.ERROR):
            assert logger.cycle() is True
        assert "Cannot save the position" in caplog.text
        share.append(CURRENT, lines(10))
        logger.cycle()
        assert [len(batch) for batch in probe.written] == [1, 1]

    def test_a_restart_from_the_saved_position_writes_only_the_new_rows(self, tmp_path):
        text = HEADER + lines(0, 10, 20)
        saved = Position(CURRENT, len((HEADER + lines(0, 10)).encode()))
        state_file = tmp_path / "state.json"
        pro.write_json(state_file, pro.position_state(saved))
        logger, _, probe = self.logger({CURRENT: text}, pro.load_position(state_file))
        logger.cycle()
        assert [len(batch) for batch in probe.written] == [1]

    def test_an_unreadable_share_fails_the_poll_and_logs_the_first_and_every_tenth(self, caplog):
        logger, share, probe = self.logger({CURRENT: HEADER})
        share.failure = ShareError("listing the share failed: TimeoutError")
        with caplog.at_level(logging.ERROR):
            results = [logger.cycle() for _ in range(12)]
        assert results == [False] * 12
        assert caplog.text.count("Cannot read the Pro's share") == 2
        share.failure = None
        with caplog.at_level(logging.INFO):
            assert logger.cycle() is True
        assert "readable again after 12" in caplog.text

    def test_a_share_with_no_values_file_fails_the_poll(self):
        logger, _, probe = self.logger({"history.txt": "{}"})
        assert logger.cycle() is False

    def test_rows_that_are_all_bad_still_move_the_position(self):
        text = HEADER + "garbage;;\n"
        logger, _, probe = self.logger({CURRENT: text})
        assert logger.cycle() is True
        assert probe.written == []
        assert probe.saved == [{"file": CURRENT, "offset": len(text.encode())}]

    def test_the_loop_sleeps_the_poll_interval_between_polls(self):
        logger, _, probe = self.logger({CURRENT: HEADER + lines(0)})
        assert logger.run(max_cycles=3) == 0
        assert probe.sleeps == [60, 60]

    def test_a_once_poll_that_fails_exits_with_one(self):
        logger, share, _ = self.logger({CURRENT: HEADER})
        share.failure = ShareError("x")
        assert logger.run(max_cycles=1) == 1


class TestStaleAlert:
    def logger(self, **kwargs):
        # The share has a file, but the rows in it never grow
        return TestLogger().logger({CURRENT: HEADER + lines(0)}, **kwargs)

    def test_no_row_for_the_limit_mails_once(self):
        logger, share, probe = self.logger()
        logger.cycle()
        share.append(CURRENT, "")
        probe.clock.now += 599
        logger.cycle()
        assert probe.mails == []
        probe.clock.now += 2
        logger.cycle()
        assert len(probe.mails) == 1
        assert "[RedHouse WARNING] AirVisual Pro" in probe.mails[0][1]
        assert "10 min" in probe.mails[0][2]

    def test_it_does_not_mail_again_within_six_hours_and_does_again_after(self):
        logger, _, probe = self.logger()
        logger.cycle()
        probe.clock.now += 601
        logger.cycle()
        probe.clock.now += 6 * 3600 - 700
        logger.cycle()
        assert len(probe.mails) == 1
        probe.clock.now += 700
        logger.cycle()
        assert len(probe.mails) == 2

    def test_a_row_resets_the_quiet_time(self):
        logger, share, probe = self.logger()
        logger.cycle()
        probe.clock.now += 500
        share.append(CURRENT, lines(10))
        logger.cycle()
        probe.clock.now += 500
        logger.cycle()
        assert probe.mails == []

    def test_a_mail_that_fails_is_tried_again_after_ten_minutes(self):
        attempts = []

        def failing(subject, body):
            attempts.append(clock.now)
            return False

        clock = Clock()
        logger, _, _ = TestLogger().logger({CURRENT: HEADER}, clock=clock, mail=failing)
        logger.cycle()
        clock.now += 601
        logger.cycle()
        clock.now += 300
        logger.cycle()
        assert len(attempts) == 1
        clock.now += 301
        logger.cycle()
        assert len(attempts) == 2

    def test_a_mail_that_raises_does_not_stop_the_poll(self, caplog):
        def broken(subject, body):
            raise RuntimeError("mail down")

        clock = Clock()
        logger, _, probe = TestLogger().logger({CURRENT: HEADER}, clock=clock, mail=broken)
        clock.now += 601
        with caplog.at_level(logging.ERROR):
            assert logger.cycle() is True
        assert "The stale mail failed" in caplog.text

    def test_a_dead_share_counts_as_no_row(self):
        clock = Clock()
        logger, share, probe = TestLogger().logger({CURRENT: HEADER}, clock=clock)
        share.failure = ShareError("down")
        clock.now += 601
        logger.cycle()
        assert len(probe.mails) == 1


class TestState:
    def test_no_file_is_a_first_start(self, tmp_path):
        assert pro.load_position(tmp_path / "state.json") is None

    def test_the_saved_position_is_read_back(self, tmp_path):
        path = tmp_path / "state.json"
        pro.write_json(path, pro.position_state(Position(CURRENT, 123)))
        assert pro.load_position(path) == Position(CURRENT, 123)

    @pytest.mark.parametrize(
        "state",
        [
            {"offset": 1},
            {"file": CURRENT},
            {"file": "history.txt", "offset": 1},
            {"file": CURRENT, "offset": -1},
            {"file": CURRENT, "offset": "7"},
            {"file": CURRENT, "offset": True},
            [1, 2],
        ],
    )
    def test_a_file_that_is_wrong_aborts_the_start(self, tmp_path, state):
        path = tmp_path / "state.json"
        pro.write_json(path, state)
        with pytest.raises(ValueError):
            pro.load_position(path)

    def test_a_file_that_is_not_json_aborts_the_start(self, tmp_path):
        path = tmp_path / "state.json"
        path.write_text("{", encoding="utf-8")
        with pytest.raises(ValueError, match="not valid JSON"):
            pro.load_position(path)


class TestSettings:
    def test_the_settings_of_the_config_file_are_valid(self):
        import yaml

        section = yaml.safe_load(open("config/config.yaml", encoding="utf-8"))["airvisual_pro"]
        assert pro.validate_settings(section)["location"] == "office"

    def test_a_missing_key_raises(self):
        for key in pro.SETTINGS_KEYS:
            section = {name: value for name, value in SECTION.items() if name != key}
            with pytest.raises(ValueError, match=f"airvisual_pro.{key}"):
                pro.validate_settings(section)

    @pytest.mark.parametrize("value", [0, -1, 1.5, True, "60"])
    def test_an_interval_must_be_a_positive_integer(self, value):
        with pytest.raises(ValueError, match="poll_interval_s"):
            pro.validate_settings({**SECTION, "poll_interval_s": value})

    def test_a_relative_path_is_relative_to_the_repository(self, tmp_path):
        assert pro.resolve_path("data/x.json") == pro.REPO / "data" / "x.json"
        assert pro.resolve_path(str(tmp_path / "x.json")) == tmp_path / "x.json"


class TestMain:
    def config(self, **env):
        return SimpleNamespace(
            airvisual_pro_section=SECTION,
            influxdb_bucket_air_quality="air_quality_test",
            influxdb_org="org",
        )

    @pytest.mark.parametrize("missing", ["AIRVISUAL_PRO_SMB_USER", "AIRVISUAL_PRO_SMB_PASSWORD"])
    def test_a_missing_login_stops_the_start_and_the_message_names_the_variable(
        self, missing, tmp_path, caplog
    ):
        config = Config()
        env = {"AIRVISUAL_PRO_SMB_USER": USER, "AIRVISUAL_PRO_SMB_PASSWORD": PASSWORD}
        del env[missing]
        with patch.dict(os.environ, env):
            os.environ.pop(missing, None)
            with patch.object(pro, "get_config", return_value=config):
                with patch.object(pro, "resolve_path", return_value=tmp_path / "state.json"):
                    with caplog.at_level(logging.ERROR):
                        assert pro.main(["--once", "--dry-run"]) == 1
        assert missing in caplog.text
        assert PASSWORD not in caplog.text

    def test_a_second_instance_exits_on_the_lock(self, tmp_path, caplog):
        section = {**SECTION, "lock_file": str(tmp_path / "pro.lock")}
        config = self.config()
        config.airvisual_pro_section = section
        with control_lock(timeout_s=0, path=tmp_path / "pro.lock"):
            with patch.object(pro, "get_config", return_value=config):
                with caplog.at_level(logging.ERROR):
                    assert pro.main(["--once"]) == 1
        assert "Another AirVisual Pro logger holds" in caplog.text

    def test_a_bad_state_file_stops_the_start(self, tmp_path, caplog):
        state = tmp_path / "state.json"
        state.write_text("{}", encoding="utf-8")
        section = {
            **SECTION,
            "lock_file": str(tmp_path / "pro.lock"),
            "state_file": str(state),
        }
        config = self.config()
        config.airvisual_pro_section = section
        config.airvisual_pro_smb_user = USER
        config.airvisual_pro_smb_password = PASSWORD
        with patch.object(pro, "get_config", return_value=config):
            with caplog.at_level(logging.ERROR):
                assert pro.main(["--once"]) == 1
        assert "lacks the key" in caplog.text

    def test_a_dry_run_writes_no_point_and_saves_no_position(self, tmp_path):
        state = tmp_path / "state.json"
        section = {**SECTION, "state_file": str(state)}
        config = self.config()
        config.airvisual_pro_section = section
        config.airvisual_pro_smb_user = USER
        config.airvisual_pro_smb_password = PASSWORD
        share = FakeShare({CURRENT: HEADER + lines(0, 10)})
        with patch.object(pro, "SmbShare", return_value=share):
            with patch.object(pro, "InfluxClient") as influx:
                io = pro.build_io(config, section, state, dry_run=True)
                logger = ProLogger(section, None, io)
                assert logger.cycle() is True
        influx.assert_not_called()
        assert not state.exists()
        assert logger.position.offset == len(share.files[CURRENT])

    def test_a_real_run_saves_the_position_and_writes_to_the_air_quality_bucket(self, tmp_path):
        state = tmp_path / "state.json"
        section = {**SECTION, "state_file": str(state)}
        config = self.config()
        config.airvisual_pro_smb_user = USER
        config.airvisual_pro_smb_password = PASSWORD
        share = FakeShare({CURRENT: HEADER + lines(0, 10)})
        client = MagicMock()
        with patch.object(pro, "SmbShare", return_value=share):
            with patch.object(pro, "InfluxClient", return_value=client):
                io = pro.build_io(config, section, state, dry_run=False)
                assert ProLogger(section, None, io).cycle() is True
        call = client.write_with_retry.call_args.kwargs
        assert call["bucket"] == "air_quality_test" and len(call["record"]) == 2
        assert pro.load_position(state) == Position(CURRENT, len(share.files[CURRENT]))
        client.client.close.assert_called_once()

    def test_the_share_gets_the_login_from_the_config(self):
        config = self.config()
        config.airvisual_pro_smb_user = USER
        config.airvisual_pro_smb_password = PASSWORD
        with patch.object(pro, "SmbShare") as share:
            pro.build_io(config, SECTION, pro.REPO / "x", dry_run=True)
        assert share.call_args.args == ("192.168.1.11", "airvisual", USER, PASSWORD, 20)

    def test_the_log_and_the_mail_of_a_dry_run_have_no_password(self, tmp_path, caplog):
        config = self.config()
        config.airvisual_pro_smb_user = USER
        config.airvisual_pro_smb_password = PASSWORD
        with patch.object(pro, "SmbShare"):
            io = pro.build_io(config, SECTION, tmp_path / "s.json", dry_run=True)
        with caplog.at_level(logging.INFO):
            assert io.mail("subject", "body") is False
        assert PASSWORD not in caplog.text
        assert re.search("DRY RUN: would mail subject", caplog.text)
