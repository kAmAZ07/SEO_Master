"""Offline backup checks. No application startup, database access or cleanup."""

import argparse
from datetime import datetime
from hashlib import sha256
import json
import os
from pathlib import Path
from typing import Any

from shared.recovery_archive import (
    ArchiveError, EVIDENCE, MAX_ARCHIVE, MAX_DUMP, check_retention, open_archive, recovery_objectives, seal_archive,
)


def _unique(items: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(items)
    if len(result) != len(items):
        raise ArchiveError("duplicate_field")
    return result


def audit_inventory(raw: bytes, *, snapshot: datetime, digest: str) -> dict[str, float]:
    """Assess externally supplied measurements against the authenticated snapshot."""
    inventory = json.loads(raw, object_pairs_hook=_unique)
    if (not isinstance(inventory, dict)
            or set(inventory) != {"archive_sha256", "incident", "available", "replay_days", "locks"}
            or inventory["archive_sha256"] != digest or not isinstance(inventory["locks"], list)):
        raise ArchiveError("inventory_invalid")
    rpo, rto = recovery_objectives(snapshot=snapshot, incident=datetime.fromisoformat(inventory["incident"]),
                                   available=datetime.fromisoformat(inventory["available"]))
    seen: set[str] = set()
    for row in inventory["locks"]:
        if not isinstance(row, dict) or set(row) != {"kind", "recorded", "protected_until"}:
            raise ArchiveError("invalid_storage_lock")
        recorded = datetime.fromisoformat(row["recorded"])
        check_retention(row["kind"], recorded=recorded,
                        protected_until=datetime.fromisoformat(row["protected_until"]),
                        replay_days=inventory["replay_days"])
        if recorded > snapshot:
            raise ArchiveError("record_after_snapshot")
        seen.add(row["kind"])
    if seen != EVIDENCE | {"dedup"}:
        raise ArchiveError("incomplete_inventory")
    return {"rpo_seconds": rpo.total_seconds(), "rto_seconds": rto.total_seconds()}


def _read(path: Path, limit: int) -> bytes:
    if path.is_symlink() or not path.is_file():
        raise ArchiveError("regular_file_required")
    with path.open("rb") as stream:
        data = stream.read(limit + 1)
    if not 0 < len(data) <= limit:
        raise ArchiveError("input_size_invalid")
    return data


def _create(path: Path, data: bytes) -> None:
    # Never overwrite an earlier recovery point or follow a destination link.
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags, 0o600), "wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("action", choices=("seal", "unseal", "audit"))
    parser.add_argument("source", type=Path)
    parser.add_argument("--key-id", required=True)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--snapshot")
    parser.add_argument("--sha256")
    parser.add_argument("--inventory", type=Path)
    args = parser.parse_args(argv)
    try:
        key = os.environ["SEO_RECOVERY_KEY"].encode("ascii")
        if args.action == "seal":
            if not args.output or not args.snapshot or args.inventory or args.sha256:
                raise ArchiveError("invalid_arguments")
            data = _read(args.source, MAX_DUMP)
            if key in data:
                raise ArchiveError("key_in_dump")
            blob = seal_archive(data, snapshot=datetime.fromisoformat(args.snapshot), key_id=args.key_id, key=key)
            _create(args.output, blob)
            print(sha256(blob).hexdigest())
        else:
            if not args.sha256 or args.snapshot:
                raise ArchiveError("invalid_arguments")
            recovered = open_archive(_read(args.source, MAX_ARCHIVE), expected_sha256=args.sha256, keys={args.key_id: key})
            if args.action == "audit":
                if not args.inventory or args.output:
                    raise ArchiveError("invalid_arguments")
                result = audit_inventory(_read(args.inventory, 4 * 1024 * 1024), snapshot=recovered.snapshot, digest=args.sha256)
                print(json.dumps(result))
            else:
                if not args.output or args.inventory:
                    raise ArchiveError("invalid_arguments")
                _create(args.output, recovered.data)
        return 0
    except ArchiveError as exc:
        print(str(exc))
    except (OSError, KeyError, TypeError, ValueError, RecursionError, OverflowError):
        print("recovery_input_or_key_invalid")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
