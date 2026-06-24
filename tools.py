from __future__ import annotations

import json
import os
import re
import tempfile
import threading
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

if os.name == "nt":
    import msvcrt
else:
    import fcntl


BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = Path(os.getenv("RSVP_DATA_DIR", BASE_DIR / "data"))
EVENT_PATH = DATA_DIR / "event.json"
ATTENDEES_PATH = DATA_DIR / "attendees.json"

VALID_STATUSES = {"pending", "confirmed", "declined", "maybe", "no_answer"}

_THREAD_LOCK = threading.RLock()


class RSVPDatabaseError(RuntimeError):
    """Base exception for RSVP persistence errors."""


class AttendeeNotFoundError(RSVPDatabaseError):
    """Raised when an attendee ID is not present in the JSON database."""


class InvalidStatusError(RSVPDatabaseError):
    """Raised when a record contains or receives an unsupported RSVP status."""


def utc_now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def get_event() -> dict[str, Any]:
    return _read_json(EVENT_PATH)


def list_attendees() -> list[dict[str, Any]]:
    data = _read_json(ATTENDEES_PATH)
    if not isinstance(data, list):
        raise RSVPDatabaseError("data/attendees.json must contain a JSON array.")
    return data


def list_pending_attendees(*, max_attempts: int | None = None) -> list[dict[str, Any]]:
    attendees = list_attendees()
    pending: list[dict[str, Any]] = []
    for attendee in attendees:
        if attendee.get("status") != "pending":
            continue
        if max_attempts is not None and int(attendee.get("attempts", 0)) >= max_attempts:
            continue
        pending.append(attendee)
    return pending


def get_attendee(attendee_id: str) -> dict[str, Any]:
    for attendee in list_attendees():
        if attendee.get("id") == attendee_id:
            return attendee
    raise AttendeeNotFoundError(f"Attendee {attendee_id!r} was not found.")


def record_dial_attempt(attendee_id: str) -> dict[str, Any]:
    def mutate(attendee: dict[str, Any]) -> None:
        attendee["attempts"] = int(attendee.get("attempts", 0)) + 1
        attendee["last_attempt_at"] = utc_now()
        _append_history(attendee, "dial_attempt", "Outbound SIP dial started.")

    return _update_attendee(attendee_id, mutate)


def record_dial_failure(attendee_id: str, message: str, *, final: bool = False) -> dict[str, Any]:
    def mutate(attendee: dict[str, Any]) -> None:
        attendee["last_error"] = message
        attendee["last_failure_at"] = utc_now()
        if final:
            attendee["status"] = "no_answer"
            attendee["status_updated_at"] = utc_now()
        _append_history(
            attendee,
            "dial_failed",
            f"{message}{' Marked no_answer.' if final else ''}",
            status=attendee.get("status"),
        )

    return _update_attendee(attendee_id, mutate)


def confirm_attendance(attendee_id: str, guests_count: int) -> dict[str, Any]:
    if guests_count < 0:
        raise ValueError("guests_count must be zero or greater.")

    def mutate(attendee: dict[str, Any]) -> None:
        attendee["status"] = "confirmed"
        attendee["guests_count"] = guests_count
        attendee["decline_reason"] = None
        attendee["follow_up_note"] = None
        attendee["status_updated_at"] = utc_now()
        _append_history(attendee, "status_changed", f"Confirmed for {guests_count} guest(s).")

    return _update_attendee(attendee_id, mutate)


def decline_attendance(attendee_id: str, reason: str | None = None) -> dict[str, Any]:
    clean_reason = _clean_note(reason)

    def mutate(attendee: dict[str, Any]) -> None:
        attendee["status"] = "declined"
        attendee["guests_count"] = 0
        attendee["decline_reason"] = clean_reason
        attendee["follow_up_note"] = None
        attendee["status_updated_at"] = utc_now()
        _append_history(attendee, "status_changed", clean_reason or "Declined attendance.")

    return _update_attendee(attendee_id, mutate)


def mark_maybe(attendee_id: str, follow_up_note: str | None = None) -> dict[str, Any]:
    clean_note = _clean_note(follow_up_note)

    def mutate(attendee: dict[str, Any]) -> None:
        attendee["status"] = "maybe"
        attendee["follow_up_note"] = clean_note
        attendee["status_updated_at"] = utc_now()
        _append_history(attendee, "status_changed", clean_note or "Marked as maybe.")

    return _update_attendee(attendee_id, mutate)


def mark_no_answer(attendee_id: str, reason: str | None = None) -> dict[str, Any]:
    clean_reason = _clean_note(reason)

    def mutate(attendee: dict[str, Any]) -> None:
        attendee["status"] = "no_answer"
        attendee["no_answer_reason"] = clean_reason
        attendee["status_updated_at"] = utc_now()
        _append_history(attendee, "status_changed", clean_reason or "No answer.")

    return _update_attendee(attendee_id, mutate)


def reset_attendee(attendee_id: str) -> dict[str, Any]:
    def mutate(attendee: dict[str, Any]) -> None:
        attendee["status"] = "pending"
        attendee["guests_count"] = None
        attendee["decline_reason"] = None
        attendee["follow_up_note"] = None
        attendee["no_answer_reason"] = None
        attendee["last_error"] = None
        attendee["status_updated_at"] = utc_now()
        _append_history(attendee, "status_changed", "Reset to pending.")

    return _update_attendee(attendee_id, mutate)


def summarize_statuses() -> dict[str, int]:
    summary = {status: 0 for status in VALID_STATUSES}
    for attendee in list_attendees():
        status = attendee.get("status", "pending")
        if status not in VALID_STATUSES:
            raise InvalidStatusError(f"Unsupported status {status!r} in attendee {attendee.get('id')!r}.")
        summary[status] += 1
    return summary


def _update_attendee(attendee_id: str, mutate: Any) -> dict[str, Any]:
    with _locked_attendees():
        attendees = list_attendees()
        for index, attendee in enumerate(attendees):
            if attendee.get("id") != attendee_id:
                continue
            status = attendee.get("status", "pending")
            if status not in VALID_STATUSES:
                raise InvalidStatusError(f"Unsupported status {status!r} in attendee {attendee_id!r}.")
            mutate(attendee)
            attendee["updated_at"] = utc_now()
            attendees[index] = attendee
            _write_json_atomic(ATTENDEES_PATH, attendees)
            return attendee
    raise AttendeeNotFoundError(f"Attendee {attendee_id!r} was not found.")


def _append_history(
    attendee: dict[str, Any],
    event: str,
    note: str,
    *,
    status: str | None = None,
) -> None:
    history = attendee.setdefault("history", [])
    history.append(
        {
            "timestamp": utc_now(),
            "event": event,
            "status": status or attendee.get("status"),
            "note": note,
        }
    )


def _clean_note(value: str | None) -> str | None:
    if not value:
        return None
    return re.sub(r"\s+", " ", value).strip()[:500] or None


def _read_json(path: Path) -> Any:
    try:
        with path.open("r", encoding="utf-8") as file:
            return json.load(file)
    except FileNotFoundError as exc:
        raise RSVPDatabaseError(f"Required data file is missing: {path}") from exc
    except json.JSONDecodeError as exc:
        raise RSVPDatabaseError(f"Invalid JSON in {path}: {exc}") from exc


def _write_json_atomic(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        "w",
        encoding="utf-8",
        dir=path.parent,
        delete=False,
        newline="\n",
    ) as temp_file:
        json.dump(data, temp_file, indent=2)
        temp_file.write("\n")
        temp_name = temp_file.name
    os.replace(temp_name, path)


@contextmanager
def _locked_attendees() -> Any:
    lock_path = ATTENDEES_PATH.with_suffix(".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with _THREAD_LOCK, lock_path.open("a+b") as lock_file:
        lock_file.seek(0)
        if not lock_file.read(1):
            lock_file.write(b"0")
            lock_file.flush()
        lock_file.seek(0)
        if os.name == "nt":
            msvcrt.locking(lock_file.fileno(), msvcrt.LK_LOCK, 1)
        else:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            lock_file.seek(0)
            if os.name == "nt":
                msvcrt.locking(lock_file.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)

