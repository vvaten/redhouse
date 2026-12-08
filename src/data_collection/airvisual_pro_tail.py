"""Tail the values file of the AirVisual Pro on its Samba share, across rotations.

The Pro writes `YYYYMM_AirVisual_values.txt` in the root of the share. At a clock
change it moves its files into `archiveN/` and starts a new file, often of the
same name. At a month change the old file stays and a new one starts.

`Tail.batches` reads from a position (file, offset) and yields a batch per chunk.
It never keeps a position: the caller commits the position after a batch is
stored, so a failed store re-reads the chunk, and the rows are keyed by time.

The password stays in the closure of `SmbShare`. An error from the SMB library is
named by its type only: its text may hold the user or the host.
"""

import posixpath
import re
from collections.abc import Generator
from dataclasses import dataclass
from typing import Optional

import smbclient

from src.common.logger import setup_logger
from src.data_collection import airvisual_pro_rows as rows

logger = setup_logger(__name__, "airvisual_pro.log")

VALUES_FILE = re.compile(r"^\d{6}_AirVisual_values\.txt$")
ARCHIVE_DIR = re.compile(r"^archive(\d+)$")
CHUNK_BYTES = 256 * 1024
SMB_PORT = 445


@dataclass(frozen=True)
class Position:
    """The file in the root of the share and the byte offset of the next unread byte."""

    file: str
    offset: int


@dataclass(frozen=True)
class Batch:
    """The rows of one chunk and the position after it."""

    rows: list
    position: Position
    bad_rows: int


class ShareError(Exception):
    """The share cannot be read. The message names the failure by type, never by text."""


class SmbShare:
    """The share of the Pro, read only: it opens files for reading and lists folders."""

    def __init__(self, host: str, share: str, user: str, password: str, timeout_s: int):
        self._base = f"\\\\{host}\\{share}"
        self._host = host
        self._user = user
        self._password = password
        self._timeout_s = timeout_s
        self._registered = False

    def _path(self, relative: str) -> str:
        return self._base + ("\\" + relative.replace("/", "\\") if relative else "")

    def _call(self, action: str, function, *args):
        """Run an SMB call; a failure drops the session and raises ShareError."""
        try:
            if not self._registered:
                smbclient.register_session(
                    self._host,
                    username=self._user,
                    password=self._password,
                    port=SMB_PORT,
                    connection_timeout=self._timeout_s,
                )
                self._registered = True
            return function(*args)
        except Exception as error:
            self.close()
            raise ShareError(f"{action} failed: {type(error).__name__}") from None

    def close(self) -> None:
        self._registered = False
        try:
            smbclient.reset_connection_cache()
        except Exception as error:
            logger.warning(f"Cannot close the SMB session: {type(error).__name__}")

    def _names(self, relative: str) -> list:
        return [
            (entry.name, entry.is_dir(), entry.stat().st_size)
            for entry in smbclient.scandir(self._path(relative))
        ]

    def list_root(self) -> dict:
        """The values files in the root of the share, as {name: size}."""
        entries = self._call("listing the share", self._names, "")
        return {name: size for name, is_dir, size in entries if VALUES_FILE.match(name)}

    def find_archive(self, name: str) -> Optional[str]:
        """The path, below the share, of the copy of `name` in the newest archive folder
        that holds one; None when no archive does."""
        entries = self._call("listing the share", self._names, "")
        folders = sorted(
            (int(match.group(1)), folder)
            for folder, is_dir, _ in entries
            if is_dir and (match := ARCHIVE_DIR.match(folder))
        )
        for _, folder in reversed(folders):
            inner = self._call("listing an archive", self._names, folder)
            if any(inner_name == name and not is_dir for inner_name, is_dir, _ in inner):
                return posixpath.join(folder, name)
        return None

    def size(self, relative: str) -> int:
        return int(
            self._call("reading a file size", lambda: smbclient.stat(self._path(relative)).st_size)
        )

    def read(self, relative: str, offset: int, length: int) -> bytes:
        def read_bytes() -> bytes:
            with smbclient.open_file(self._path(relative), mode="rb", buffering=0) as handle:
                handle.seek(offset)
                # A read may return less than asked: the negotiated read size limits it
                data = b""
                while len(data) < length:
                    piece = handle.read(length - len(data))
                    if not piece:
                        break
                    data += piece
                return data

        return self._call("reading a file", read_bytes)


def _complete_lines(data: bytes) -> tuple:
    """(the text up to the last newline, the number of bytes it takes)."""
    end = data.rfind(b"\n") + 1
    return data[:end].decode("utf-8", errors="replace"), end


class Tail:
    """Reads the new rows of the Pro's values file from a share."""

    def __init__(self, share):
        self.share = share
        self._columns = rows.STANDARD_COLUMNS
        self._warned_gone: Optional[str] = None

    def first_position(self) -> Optional[Position]:
        """The start of the newest values file, None when the share has none."""
        names = sorted(self.share.list_root())
        return Position(names[-1], 0) if names else None

    def batches(self, position: Position) -> Generator[Batch, None, None]:
        """The batches from `position` to the end of the data now there. Raises ShareError."""
        root = self.share.list_root()
        while True:
            name, offset = position.file, position.offset
            if name in root and root[name] >= offset:
                end = yield from self._read_file(name, name, offset, root[name])
                newer = sorted(other for other in root if other > name)
                if not newer:
                    return
                self._drop_partial_line(name, end.offset, root[name])
                position = Position(newer[0], 0)
                continue
            following = yield from self._finish_rotated(position, root)
            if following is None:
                return
            position = following

    def _drop_partial_line(self, name: str, offset: int, size: int) -> None:
        if size > offset:
            logger.warning(f"{name} ends in a partial line of {size - offset} bytes: dropped")

    def _finish_rotated(
        self, position: Position, root: dict
    ) -> Generator[Batch, None, Optional[Position]]:
        """The tracked file left the root or shrank: finish it from its archive copy, then
        move to the new file. Returns the next position, None when there is no new file yet."""
        name = position.file
        copy = self.share.find_archive(name)
        if copy is None:
            if self._warned_gone != name:
                self._warned_gone = name
                logger.warning(f"{name} is gone and no archive holds it: its unread rows are lost")
        else:
            self._warned_gone = None
            end = self.share.size(copy)
            if end > position.offset:
                logger.info(f"Finishing {name} from {copy}")
            yield from self._read_file(copy, name, position.offset, end)
        if name in root:
            return Position(name, 0)
        newer = sorted(other for other in root if other > name)
        return Position(newer[0], 0) if newer else None

    def _read_file(
        self, path: str, name: str, offset: int, size: int
    ) -> Generator[Batch, None, Position]:
        """Yield the batches of `path` from `offset` to `size`; returns the position after
        the last complete line. `name` is the file the position names."""
        while offset < size:
            data = self.share.read(path, offset, min(CHUNK_BYTES, size - offset))
            text, used = _complete_lines(data)
            if used == 0:
                if len(data) == CHUNK_BYTES:
                    raise ShareError(f"{name} has a line over {CHUNK_BYTES} bytes")
                break
            offset += used
            batch_rows, bad = self._parse(text, name)
            yield Batch(batch_rows, Position(name, offset), bad)
        return Position(name, offset)

    def _parse(self, text: str, name: str) -> tuple:
        parsed = []
        bad = 0
        for line in text.splitlines():
            if not line.strip():
                continue
            try:
                if rows.is_header(line):
                    self._columns = rows.parse_header(line)
                    continue
                row = rows.parse_row(line, self._columns)
            except rows.RowError as error:
                bad += 1
                if bad == 1:
                    logger.warning(f"{name}: a row was skipped: {error}")
                continue
            if row is not None:
                parsed.append(row)
        return parsed, bad
