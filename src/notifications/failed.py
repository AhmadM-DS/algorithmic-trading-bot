"""
failed.py
Keep Discord messages that couldn't be posted in an append-only JSON-lines file until they're resent
"""

#Standard Library
from dataclasses import dataclass
from datetime import date, datetime
import json
import os
from pathlib import Path
import threading
import uuid

#Local Imports
from errors import UNREADABLE_ERRORS
from logger import ChangeLog, health_log

FAILED = "failed"
CARRIED = "carried"
REPORT = "report"
ORIGINS = (FAILED, CARRIED, REPORT)
CARRY = "carry"

@dataclass(frozen=True)
class FailedMessage:
    """One part that couldn't be posted: failed_at is UTC; message is the part as it was sent (already redacted);
    origin is FAILED, CARRIED (moved from an earlier day's file) or REPORT (the end-of-day summary)"""
    id: str
    failed_at: datetime
    kind: str
    asset: str | None
    message: str
    origin: str = FAILED

@dataclass(frozen=True)
class Rotation:
    """What one rotation saw, from the read it renamed under: path is the day's renamed file; unsent the day's own
    parts that never went out (waiting or dropped; not carried ones or report lines); carried the parts moved to the
    new file"""
    path: Path
    unsent: list
    carried: list

def _waiting(failed: list, marks: dict) -> list:
    """Return the saved parts with no sent or dropped line"""
    done = marks["sent"] | marks["dropped"]
    return [message for message in failed if message.id not in done]

class FailedLog:
    """One process's failed-message file

    Each failed part is one line {"id", "failed_at", "kind", "asset", "message"}, plus "origin" when it isn't FAILED.
    A resend appends {"sent": id}; a part Discord refuses on its own gets {"dropped": id, "reason"}; nothing is ever
    rewritten. Pending = failed ids with no sent or dropped line, read from the file each time, so a restart loses
    nothing. A rotation writes the parts it carries to <name>.carry, under their own ids, and moves them into the new
    file; a carry left behind is moved in at the next read. Moving in skips parts whose id is already in the file, so
    a crash or a failure at any step never loses a part and never makes one wait twice.
    """
    def __init__(self, path: Path):
        self.path = Path(path)
        self.carry_path = self.path.with_name(f"{self.path.name}.carry")
        self.lock = threading.Lock()
        self.bad_lines = ChangeLog(health_log)
        self.carry_problems = ChangeLog(health_log)
        with self.lock:
            self._settle_carry()

    def _settle_carry(self):
        """Move a carry's parts into the file, leaving out those whose id is already there, then remove the carry; a
        failure is logged once and tried again at the next read, never raised. The caller holds the lock."""
        if not self.carry_path.exists():
            return
        try:
            present = {message.id for message in self._parse()[0]}
            moved = [line for line in self.carry_path.read_text(encoding="utf-8", errors="replace").splitlines()
                     if line.strip() and _record_id(line) not in present]
            if moved:
                _append_lines(self.path, moved)
            self.carry_path.unlink()
        except OSError as error:
            self.carry_problems.failed(CARRY, f"Couldn't move the parts in {self.carry_path.name} into "
                                              f"{self.path.name} ({type(error).__name__}: {error}); tried again at "
                                              "the next read")
            return
        self.carry_problems.recovered(CARRY, f"Moved the parts in {self.carry_path.name} into {self.path.name}")

    def _append(self, records: list):
        """Add records to the end of the file, one JSON line each"""
        with self.lock:
            _append_lines(self.path, [json.dumps(record) for record in records])

    def save(self, kind: str, asset: str | None, parts: list, failed_at: datetime, origin: str = FAILED):
        """Save parts that couldn't be posted, in order

        Parameters:
            kind (str): The kind they were routed as
            asset (str | None): Their asset, if any
            parts (list): The parts' text as they were sent
            failed_at (datetime): When posting failed (UTC)
            origin (str): FAILED, or REPORT for the end-of-day summary
        """
        self._append([_record(kind, asset, part, failed_at, origin) for part in parts])

    def mark_sent(self, message_id: str):
        """Record that one saved part has now been posted

        Parameters:
            message_id (str): The id from FailedMessage.id
        """
        self._append([{"sent": message_id}])

    def mark_dropped(self, message_id: str, reason: str):
        """Record that Discord refused one saved part on its own, so it isn't tried again

        Parameters:
            message_id (str): The id from FailedMessage.id
            reason (str): Discord's answer, e.g. "status 400"
        """
        self._append([{"dropped": message_id, "reason": reason}])

    def _read_line(self, number: int, line: str):
        """Return a FailedMessage, ("sent" or "dropped", id), or None for a line that can't be read (logged once)"""
        try:
            record = json.loads(line)
            for mark in ("sent", "dropped"):
                if mark in record:
                    return mark, str(record[mark])
            failed_at = datetime.fromisoformat(record["failed_at"])
            if failed_at.tzinfo is None:
                raise ValueError(f"failed_at {record['failed_at']!r} has no time zone")
            asset = record["asset"]
            if asset is not None and not isinstance(asset, str):
                raise TypeError(f"asset {asset!r} isn't text")
            origin = record.get("origin", FAILED)
            if origin not in ORIGINS:
                raise ValueError(f"origin {origin!r} isn't one of {ORIGINS}")
            return FailedMessage(id=str(record["id"]), failed_at=failed_at, kind=str(record["kind"]),
                                 asset=asset, message=str(record["message"]), origin=origin)
        except (*UNREADABLE_ERRORS, RecursionError) as error:
            self.bad_lines.failed(number, f"Unreadable line {number} in {self.path.name} skipped: "
                                          f"{type(error).__name__}: {error}")
            return None

    def _read(self) -> tuple:
        """Return (every saved part in order, {"sent": ids, "dropped": ids})"""
        with self.lock:
            return self._read_unlocked()

    def _read_unlocked(self) -> tuple:
        """_read for a caller already holding the lock: a carry left behind is moved in first"""
        self._settle_carry()
        return self._parse()

    def _parse(self) -> tuple:
        """Return the file's (parts, marks) as it stands; the caller holds the lock"""
        failed, marks = [], {"sent": set(), "dropped": set()}
        if not self.path.exists():
            return failed, marks
        text = self.path.read_text(encoding="utf-8", errors="replace")
        for number, line in enumerate(text.splitlines(), start=1):
            if not line.strip():
                continue
            item = self._read_line(number, line)
            if isinstance(item, FailedMessage):
                failed.append(item)
            elif item is not None:
                marks[item[0]].add(item[1])
        return failed, marks

    def pending(self) -> list:
        """Return every saved part not yet resent or dropped, in the order it was saved

        Returns:
            A list of FailedMessage; empty when there's no file
        """
        return _waiting(*self._read())

    def unsent(self) -> list:
        """Return every saved part that never went out, waiting or dropped, from one read of the file

        Returns:
            A list of FailedMessage
        """
        failed, marks = self._read()
        return [message for message in failed if message.id not in marks["sent"]]

    def dropped(self) -> list:
        """Return every saved part Discord refused on its own

        Returns:
            A list of FailedMessage
        """
        failed, marks = self._read()
        return [message for message in failed if message.id in marks["dropped"]]

    def _rotated_path(self, day: date) -> Path:
        """Return <name>.<day>, or <name>.<day>-2, -3 ... when that exists"""
        target = self.path.with_name(f"{self.path.name}.{day.isoformat()}")
        copy = 2
        while target.exists():
            target = self.path.with_name(f"{self.path.name}.{day.isoformat()}-{copy}")
            copy += 1
        return target

    def rotate(self, day: date, carry: tuple = (), sent: set = frozenset()) -> Rotation | None:
        """Move the file aside as <name>.<day> (then -2, -3 ... if that exists) so the next day starts empty, keeping
        the waiting parts of the carry kinds in the new file, marked CARRIED with their first failure time

        Reading, renaming and carrying happen under one hold of the lock, so a part saved meanwhile is either carried
        or saved to the new file. A REPORT part is never carried: the next report replaces it. A carried part keeps
        its id, so a carry left by a failure at any step adds nothing already waiting when it's moved in.

        Parameters:
            day (date): The New York trading day the file covers
            carry (tuple): The kinds whose waiting parts move to the new file
            sent (set): Ids posted whose sent mark couldn't be written; treated as sent

        Returns:
            The Rotation, or None when there was no file
        """
        with self.lock:
            failed, marks = self._read_unlocked()
            if not self.path.exists():
                return None
            marks["sent"] |= set(sent)
            carried = [message for message in _waiting(failed, marks) if message.kind in carry
                       and message.origin != REPORT]
            target = self._rotated_path(day)
            if carried:
                self._add_to_carry(carried)
            self.path.rename(target)
            self.bad_lines.clear()
            self._settle_carry()
        unsent = [message for message in failed if message.id not in marks["sent"] and message.origin == FAILED]
        return Rotation(path=target, unsent=unsent, carried=carried)

    def _add_to_carry(self, carried: list):
        """Add each carried part to carry_path as a CARRIED record under its own id"""
        _append_lines(self.carry_path, [json.dumps(_record(message.kind, message.asset, message.message,
                                                           message.failed_at, CARRIED, message.id))
                                        for message in carried])

def _append_lines(path: Path, lines: list):
    """Add lines to the end of a file, first ending a line a crash cut off, so the next one is still read"""
    with path.open("a+b") as file:
        file.seek(0, os.SEEK_END)
        if file.tell():
            file.seek(-1, os.SEEK_END)
            if file.read(1) != b"\n":
                file.write(b"\n")
        file.write("".join(f"{line}\n" for line in lines).encode("utf-8"))

def _record_id(line: str) -> str | None:
    """Return the id of one saved line, or None when it has none that can be read"""
    try:
        record = json.loads(line)
    except (ValueError, RecursionError):
        return None
    return str(record["id"]) if isinstance(record, dict) and "id" in record else None

def _record(kind: str, asset: str | None, message: str, failed_at: datetime, origin: str,
            message_id: str | None = None) -> dict:
    """Return one saved part's JSON record, with a new id unless one is given; origin is written only when it isn't
    FAILED"""
    record = {"id": message_id or uuid.uuid4().hex, "failed_at": failed_at.isoformat(), "kind": kind, "asset": asset,
              "message": message}
    if origin != FAILED:
        record["origin"] = origin
    return record
