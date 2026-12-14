"""Offline recovery of small PostgreSQL dumps. No runtime database or deletion privileges."""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from hmac import compare_digest
import re
from typing import Mapping

from cryptography.fernet import Fernet, InvalidToken

from shared.schema_state import CORE_HEAD, MANAGEMENT_HEAD


MAX_DUMP = 64 * 1024 * 1024
MAX_ARCHIVE = 2 * MAX_DUMP
EVIDENCE = frozenset({"audit", "approval", "operation", "receipt", "verification", "rollback", "report"})
KEY_ID = re.compile(rb"[A-Za-z0-9_-]{1,64}")
DUMP_START = re.compile(rb"--\r?\n-- PostgreSQL database dump\r?\n--\r?\n\r?\n")
DUMP_GUARD = re.compile(rb"\\restrict ([A-Za-z0-9]+)\r?\n")
DUMP_END = re.compile(rb"(?m)^--\r?\n-- PostgreSQL database dump complete\r?\n--"
                      rb"(?:\r?\n[\r\n]*\\unrestrict ([A-Za-z0-9]+))?[\r\n]*\Z")


class ArchiveError(ValueError):
    """Safe error code without material from the keyring or archive."""


def _utc(value: datetime) -> datetime:
    if value.utcoffset() is None:
        raise ArchiveError("timezone_required")
    return value.astimezone(timezone.utc)


def check_retention(kind: str, *, recorded: datetime, protected_until: datetime, replay_days: int = 30) -> None:
    """Validate an observed storage lock. Never authorize a purge based on age."""
    if (kind not in EVIDENCE | {"dedup"} or not isinstance(replay_days, int)
            or isinstance(replay_days, bool) or replay_days < 1):
        raise ArchiveError("invalid_retention_policy")
    days = max(30, replay_days) if kind == "dedup" else 365
    if (_utc(protected_until) - _utc(recorded)).days < days:
        raise ArchiveError("retention_too_short")


def recovery_objectives(*, snapshot: datetime, incident: datetime, available: datetime) -> tuple[timedelta, timedelta]:
    rpo = _utc(incident) - _utc(snapshot)
    rto = _utc(available) - _utc(incident)
    if not timedelta() <= rpo <= timedelta(days=1):
        raise ArchiveError("rpo_out_of_range")
    if not timedelta() <= rto <= timedelta(hours=4):
        raise ArchiveError("rto_out_of_range")
    return rpo, rto


@dataclass(frozen=True, repr=False)
class RecoveredDump:
    snapshot: datetime
    data: bytes


def _manifest(key_id: bytes, snapshot: datetime, data: bytes) -> bytes:
    return b"|".join((b"seo-postgres-v1", key_id, _utc(snapshot).isoformat().encode(),
                      CORE_HEAD.encode(), MANAGEMENT_HEAD.encode(), str(len(data)).encode(),
                      sha256(data).hexdigest().encode()))


def _check_dump(data: bytes) -> None:
    # Accept plain, data-bearing pg_dump COPY format only. Never assign the
    # currently installed schema version to an older or partial dump.
    for table, head in ((b"alembic_version", CORE_HEAD), (b"management_alembic_version", MANAGEMENT_HEAD)):
        marker = b"COPY public." + table + b" (version_num) FROM stdin;"
        if data.count(marker) != 1 or not re.search(
            rb"(?m)^" + re.escape(marker) + rb"\r?\n" + re.escape(head.encode()) + rb"\r?\n\\\.\r?$", data
        ):
            raise ArchiveError("dump_schema_mismatch")
    # Both COPY sections can precede a failed pg_dump. Recent PostgreSQL
    # clients also wrap the script in a matching pair of psql commands.
    start = DUMP_START.match(data)
    end = DUMP_END.search(data)
    if not start or not end:
        raise ArchiveError("dump_incomplete")
    if data.startswith(b"\\restrict", start.end()):
        guard = DUMP_GUARD.match(data, start.end())
        if not guard or guard.group(1) != end.group(1):
            raise ArchiveError("dump_incomplete")
    elif end.group(1) is not None:
        raise ArchiveError("dump_incomplete")


def seal_archive(data: bytes, *, snapshot: datetime, key_id: str, key: bytes) -> bytes:
    label = key_id.encode()
    if not KEY_ID.fullmatch(label) or not 0 < len(data) <= MAX_DUMP:
        raise ArchiveError("invalid_archive_input")
    _check_dump(data)
    try:
        cipher = Fernet(key)
    except ValueError:
        raise ArchiveError("archive_key_invalid") from None
    # The untrusted lookup label is repeated inside the authenticated manifest.
    return label + b"\n" + cipher.encrypt(_manifest(label, snapshot, data) + b"\n" + data)


def open_archive(blob: bytes, *, expected_sha256: str, keys: Mapping[str, bytes]) -> RecoveredDump:
    if (len(blob) > MAX_ARCHIVE or not re.fullmatch(r"[a-f0-9]{64}", expected_sha256)
            or not compare_digest(sha256(blob).hexdigest(), expected_sha256)):
        raise ArchiveError("archive_digest_invalid")
    label, _, token = blob.partition(b"\n")
    if not KEY_ID.fullmatch(label) or not token:
        raise ArchiveError("archive_invalid")
    try:
        plain = Fernet(keys[label.decode("ascii")]).decrypt(token)
        header, _, data = plain.partition(b"\n")
        snapshot = datetime.fromisoformat(header.split(b"|", 3)[2].decode("ascii"))
        if not 0 < len(data) <= MAX_DUMP or not compare_digest(header, _manifest(label, snapshot, data)):
            raise ArchiveError("manifest_invalid")
    except (InvalidToken, KeyError, ValueError, IndexError, OverflowError):
        raise ArchiveError("archive_unreadable") from None
    _check_dump(data)
    return RecoveredDump(snapshot, data)
