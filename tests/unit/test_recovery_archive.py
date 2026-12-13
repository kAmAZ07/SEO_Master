from datetime import datetime, timedelta, timezone
from hashlib import sha256
import json

import pytest
from cryptography.fernet import Fernet

from services.management_service.recovery_audit import main
from shared.schema_state import CORE_HEAD, MANAGEMENT_HEAD

from shared.recovery_archive import (
    ArchiveError, check_retention, open_archive, recovery_objectives, seal_archive,
)


NOW = datetime(2026, 12, 13, tzinfo=timezone.utc)
DAY = timedelta(days=1)
HEADER = b"--\n-- PostgreSQL database dump\n--\n\n"
FOOTER = b"--\n-- PostgreSQL database dump complete\n--\n\n"
BODY = (f"COPY public.alembic_version (version_num) FROM stdin;\n{CORE_HEAD}\n\\.\n"
        f"COPY public.management_alembic_version (version_num) FROM stdin;\n{MANAGEMENT_HEAD}\n\\.\n"
        "-- PostgreSQL fixture including private evidence\n\n").encode()
DATA = HEADER + BODY + FOOTER
GUARDED = HEADER + b"\\restrict Key123\n\n" + BODY + FOOTER + b"\\unrestrict Key123\n\n"


@pytest.mark.parametrize("data", [
    BODY + FOOTER, HEADER + BODY, DATA + b"SELECT 1;\n",
    GUARDED.split(b"\\unrestrict")[0], GUARDED.replace(b"unrestrict Key123", b"unrestrict Key124"),
    GUARDED.replace(b"\\restrict Key123\n\n", b""),
], ids=["no-header", "truncated", "trailing-sql", "no-unrestrict", "wrong-key", "no-restrict"])
def test_incomplete_dump_with_both_schema_stamps_cannot_be_sealed(data):
    with pytest.raises(ArchiveError, match="dump_incomplete"):
        seal_archive(data, snapshot=NOW, key_id="v1", key=Fernet.generate_key())


@pytest.mark.parametrize("data", [DATA, GUARDED, GUARDED.replace(b"\n", b"\r\n")])
def test_complete_pg_dump_roundtrip_preserves_bytes(data):
    key = Fernet.generate_key()
    archive = seal_archive(data, snapshot=NOW, key_id="v1", key=key)
    assert open_archive(archive, expected_sha256=sha256(archive).hexdigest(), keys={"v1": key}).data == data


def test_legacy_authenticated_but_truncated_archive_never_writes_sql(tmp_path, monkeypatch, capsys):
    key = Fernet.generate_key()
    data = HEADER + BODY
    header = "|".join(("seo-postgres-v1", "v1", NOW.isoformat(), CORE_HEAD, MANAGEMENT_HEAD,
                       str(len(data)), sha256(data).hexdigest()))
    archive = b"v1\n" + Fernet(key).encrypt(header.encode() + b"\n" + data)
    source, output = tmp_path / "legacy.enc", tmp_path / "restored.sql"
    source.write_bytes(archive)
    monkeypatch.setenv("SEO_RECOVERY_KEY", key.decode())
    assert main(["unseal", str(source), "--key-id", "v1", "--sha256", sha256(archive).hexdigest(),
                 "--output", str(output)]) == 2
    assert capsys.readouterr().out.strip() == "dump_incomplete"
    assert not output.exists()


@pytest.mark.parametrize("data", [b"incomplete", DATA + DATA, DATA.replace(CORE_HEAD.encode(), b"old"),
                                  DATA.replace(MANAGEMENT_HEAD.encode(), b"old")])
def test_missing_duplicate_and_stale_migration_stamps_are_rejected(data):
    with pytest.raises(ArchiveError, match="dump_schema_mismatch"):
        seal_archive(data, snapshot=NOW, key_id="v1", key=Fernet.generate_key())


def test_restore_requires_exact_archive_and_historical_key():
    old, new = Fernet.generate_key(), Fernet.generate_key()
    archive = seal_archive(DATA, snapshot=NOW, key_id="v1", key=old)
    pin = sha256(archive).hexdigest()
    assert DATA not in archive
    recovered = open_archive(archive, expected_sha256=pin, keys={"v1": old, "v2": new})
    assert recovered.data == DATA and recovered.snapshot == NOW
    for keys in ({"v2": new}, {"v1": new}, {"v2": old}):
        with pytest.raises(ArchiveError):
            open_archive(archive, expected_sha256=pin, keys=keys)
    other = seal_archive(DATA, snapshot=NOW - DAY, key_id="v1", key=old)
    with pytest.raises(ArchiveError):
        open_archive(other, expected_sha256=pin, keys={"v1": old})
    for broken in (archive[:-20], archive.replace(b"v1", b"v2", 1), b"invalid"):
        with pytest.raises(ArchiveError):
            open_archive(broken, expected_sha256=sha256(broken).hexdigest(), keys={"v1": old, "v2": old})


@pytest.mark.parametrize("kind,days", [
    ("audit", 365), ("approval", 365), ("operation", 365), ("receipt", 365),
    ("rollback", 365), ("verification", 365), ("report", 365), ("dedup", 30),
])
def test_exact_retention_boundary(kind, days):
    until = NOW + days * DAY
    check_retention(kind, recorded=NOW, protected_until=until)
    with pytest.raises(ArchiveError):
        check_retention(kind, recorded=NOW, protected_until=until - timedelta(microseconds=1))


def test_replay_horizon_and_invalid_policy_fail_closed():
    check_retention("dedup", recorded=NOW, protected_until=NOW + 90 * DAY, replay_days=90)
    for kind, replay in (("dedup", 90), ("dedup", 1), ("unknown", 30), ("dedup", True)):
        with pytest.raises(ArchiveError):
            check_retention(kind, recorded=NOW, protected_until=NOW + 29 * DAY, replay_days=replay)
    with pytest.raises(ArchiveError):
        check_retention("dedup", recorded=NOW, protected_until=NOW + 89 * DAY, replay_days=90)
    with pytest.raises(ArchiveError):
        check_retention("report", recorded=NOW.replace(tzinfo=None), protected_until=NOW + 365 * DAY)


def test_objectives_use_incident_and_service_recovery_not_dump_duration():
    restored = NOW + timedelta(hours=4)
    assert recovery_objectives(snapshot=NOW - DAY, incident=NOW, available=restored) == (DAY, timedelta(hours=4))
    for snapshot, available in ((NOW + DAY, restored), (NOW, NOW - DAY),
                                (NOW - DAY - timedelta(seconds=1), restored),
                                (NOW, restored + timedelta(seconds=1))):
        with pytest.raises(ArchiveError):
            recovery_objectives(snapshot=snapshot, incident=NOW, available=available)


def test_offline_roundtrip_and_storage_inventory(tmp_path, monkeypatch, capsys):
    source, archive, output, inventory = [tmp_path / name for name in ("source", "archive", "out", "inventory")]
    source.write_bytes(DATA)
    key = Fernet.generate_key().decode()
    monkeypatch.setenv("SEO_RECOVERY_KEY", key)
    seal = ["seal", str(source), "--output", str(archive), "--snapshot", NOW.isoformat(), "--key-id", "v1"]
    assert main(seal) == 0
    digest = capsys.readouterr().out.strip()
    assert digest == sha256(archive.read_bytes()).hexdigest()
    assert main(seal) == 2
    common = [str(archive), "--key-id", "v1", "--sha256", digest]
    audit = ["audit", *common, "--inventory", str(inventory)]
    kinds = ("audit", "approval", "operation", "receipt", "verification", "rollback", "report", "dedup")
    rows = [{"kind": kind, "recorded": NOW.isoformat(), "protected_until": (NOW + 365 * DAY).isoformat()} for kind in kinds]
    good = {"archive_sha256": digest, "incident": (NOW + DAY).isoformat(),
            "available": (NOW + DAY + timedelta(hours=2)).isoformat(), "replay_days": 45, "locks": rows}
    for edit in ({"archive_sha256": "0"*64}, {"locks": rows[:-1]}, {"locks": []},
                 {"locks": rows + [{**rows[0], "protected_until": NOW.isoformat()}]}, {"replay_days": 400}):
        inventory.write_text(json.dumps({**good, **edit}))
        assert main(audit) == 2
    inventory.write_text(json.dumps(good))
    assert main(audit) == 0 and not output.exists()
    unseal = ["unseal", *common, "--output", str(output)]
    monkeypatch.setenv("SEO_RECOVERY_KEY", Fernet.generate_key().decode())
    assert main(unseal) == 2 and not output.exists()
    monkeypatch.setenv("SEO_RECOVERY_KEY", key)
    assert main(unseal) == 0 and output.read_bytes() == DATA
    assert main(unseal) == 2
    logs = capsys.readouterr().out
    assert key not in logs and "private evidence" not in logs and '"rpo_seconds": 86400.0' in logs
