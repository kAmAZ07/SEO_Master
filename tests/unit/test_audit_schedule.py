"""AL-12: расписание плановых обходов (services/audit_service/scheduling.py, ТЗ §7.2).

Проверяется чистая логика: разбор cron, часовые пояса и переход на летнее время, минимальный интервал,
политика пропущенных запусков и ключ уникального запуска. База и сеть не используются.
"""
import random
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

from services.audit_service import scheduling as s

UTC = timezone.utc
NEW_YORK = ZoneInfo("America/New_York")
MOSCOW = ZoneInfo("Europe/Moscow")


def at(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=UTC)


def fire(expression: str, after: str, zone=UTC) -> str:
    return s.next_fire(s.parse_cron(expression), zone, at(after)).strftime("%Y-%m-%dT%H:%M")


# ---------------------------------------------------------------- разбор cron

@pytest.mark.parametrize("expression", [
    "0 2 * * *", "*/15 * * * *", "0 0,12 * * 1-5", "30 3 1 jan,jul *", "0 9 * * mon", "0 0 29 2 *", "5-10/5 1 * * 7",
])
def test_valid_expressions_are_accepted(expression):
    assert isinstance(s.parse_cron(expression), s.CronSpec)


@pytest.mark.parametrize("expression", [
    "", "0 2 * *", "0 2 * * * *", "60 2 * * *", "0 24 * * *", "0 2 32 * *", "0 2 * 13 *", "0 2 * * 8", "*/0 * * * *",
    "5-1 * * * *", "a b c d e", "@daily", "0 2 * * ?", "1/5 * * * *", "0 2 * * *;ls", None, 5, "0 " * 40,
])
def test_invalid_expressions_are_rejected_with_a_stable_code(expression):
    with pytest.raises(s.ScheduleError, match="^cron_invalid$"):
        s.parse_cron(expression)


def test_sunday_is_zero_or_seven():
    assert s.parse_cron("0 0 * * 0").weekdays == s.parse_cron("0 0 * * 7").weekdays == frozenset({0})


# ---------------------------------------------------------------- ближайший момент

def test_daily_hourly_and_weekly_in_utc():
    assert fire("0 2 * * *", "2026-11-02T01:59") == "2026-11-02T02:00"
    assert fire("0 2 * * *", "2026-11-02T02:00") == "2026-11-03T02:00"  # строго позже
    assert fire("15 * * * *", "2026-11-02T10:15") == "2026-11-02T11:15"
    assert fire("0 9 * * mon", "2026-11-03T00:00") == "2026-11-09T09:00"  # 2026-11-02 понедельник
    assert fire("0 0 1 * *", "2026-12-31T23:59") == "2027-01-01T00:00"
    assert fire("0 0 29 2 *", "2026-03-01T00:00") == "2028-02-29T00:00"


def test_day_of_month_and_weekday_are_alternatives_when_both_are_restricted():
    # 13-е число или пятница: первое срабатывание после 2026-11-02 (пн) это пятница 6-го, а не пятница 13-го.
    assert fire("0 0 13 * 5", "2026-11-02T00:00") == "2026-11-06T00:00"
    assert fire("0 0 13 * 5", "2026-11-06T00:00") == "2026-11-13T00:00"
    assert fire("0 0 14 * 5", "2026-11-13T00:00") == "2026-11-14T00:00"


def test_impossible_date_never_fires():
    with pytest.raises(s.ScheduleError, match="^cron_never_fires$"):
        s.next_fire(s.parse_cron("0 0 31 2 *"), UTC, at("2026-01-01T00:00"))


def test_local_time_is_converted_with_the_zone_offset():
    assert fire("0 3 * * *", "2026-11-01T23:00", MOSCOW) == "2026-11-02T00:00"  # 03:00 МСК = 00:00 UTC
    assert fire("0 3 * * *", "2026-11-01T23:00", NEW_YORK) == "2026-11-02T08:00"  # 03:00 EST = 08:00 UTC


def test_nonexistent_local_time_is_shifted_forward_and_runs_once():
    # 8 марта 2026 в Нью-Йорке часы переходят с 02:00 на 03:00: 02:30 не существует.
    assert fire("30 2 * * *", "2026-03-07T12:00", NEW_YORK) == "2026-03-08T07:30"  # 03:30 EDT
    assert fire("30 2 * * *", "2026-03-08T07:30", NEW_YORK) == "2026-03-09T06:30"  # 02:30 EDT
    # 02:30 и 03:30 дают один момент: второго запуска нет.
    first = s.next_fire(s.parse_cron("30 2,3 * * *"), NEW_YORK, at("2026-03-07T12:00"))
    second = s.next_fire(s.parse_cron("30 2,3 * * *"), NEW_YORK, first)
    assert first == at("2026-03-08T07:30") and second == at("2026-03-09T06:30")


def test_ambiguous_local_time_runs_once_at_the_first_occurrence():
    # 1 ноября 2026 в 02:00 EDT часы возвращаются на 01:00 EST: 01:30 бывает дважды.
    first = s.next_fire(s.parse_cron("30 1 * * *"), NEW_YORK, at("2026-10-31T12:00"))
    second = s.next_fire(s.parse_cron("30 1 * * *"), NEW_YORK, first)
    assert first == at("2026-11-01T05:30") and second == at("2026-11-02T06:30")


def test_next_fire_is_strictly_increasing_across_a_year_of_dst_changes():
    spec, moment = s.parse_cron("30 2 * * *"), at("2026-01-01T00:00")
    seen = []
    for _ in range(400):
        moment = s.next_fire(spec, NEW_YORK, moment)
        seen.append(moment)
    assert seen == sorted(set(seen)) and len(seen) == 400
    assert max(b - a for a, b in zip(seen, seen[1:])) <= timedelta(hours=25)
    assert min(b - a for a, b in zip(seen, seen[1:])) >= timedelta(hours=23)


def test_naive_moment_is_a_programming_error():
    with pytest.raises(ValueError):
        s.next_fire(s.parse_cron("0 2 * * *"), UTC, datetime(2026, 11, 2))


# ---------------------------------------------------------------- пояс и проверка расписания

def test_zone_names():
    assert s.load_zone("UTC") is UTC and s.load_zone("Etc/UTC") is UTC
    assert s.load_zone("Europe/Moscow").utcoffset(datetime(2026, 11, 2)) == timedelta(hours=3)
    for bad in ("Mars/Base", "", "../etc/passwd", "x" * 65, None, 5):
        with pytest.raises(s.ScheduleError, match="^timezone_(unknown|invalid)$"):
            s.load_zone(bad)
    with pytest.raises(s.ScheduleError, match="^timezone_unknown$"):
        s.load_zone("Europe/Nowhere")


def test_zone_resolver_is_injectable():
    assert s.load_zone("Any/Name", resolver=lambda name: MOSCOW) is MOSCOW


NOW = at("2026-11-02T10:00")


@pytest.mark.parametrize("cron, zone, policy, code", [
    ("*/5 * * * *", "UTC", "skip", "interval_too_short"),
    ("0,30 * * * *", "UTC", "skip", "interval_too_short"),
    ("0 2 * * *", "Mars/Base", "skip", "timezone_unknown"),
    ("0 2 * * *", "UTC", "all", "catch_up_invalid"),
    ("bad", "UTC", "skip", "cron_invalid"),
    ("0 0 31 2 *", "UTC", "skip", "cron_never_fires"),
])
def test_invalid_schedules_are_rejected(cron, zone, policy, code):
    with pytest.raises(s.ScheduleError, match=f"^{code}$"):
        s.validate_schedule(cron, zone, policy, NOW)


@pytest.mark.parametrize("cron", ["0 * * * *", "0 */2 * * *", "30 3 * * *", "0 3 * * 1", "0 2 1 * *"])
def test_schedules_not_more_often_than_hourly_are_accepted(cron):
    s.validate_schedule(cron, "Europe/Moscow", "run_once", NOW)


# ---------------------------------------------------------------- пропущенные запуски

DAILY, GRACE = s.parse_cron("0 2 * * *"), s.MISFIRE_GRACE_SECONDS


def decide(due, now, policy="skip"):
    return s.decide(DAILY, UTC, at(due), policy, at(now))


def test_not_due_changes_nothing():
    result = decide("2026-11-03T02:00", "2026-11-03T01:59")
    assert (result.outcome, result.run_slot, result.next_fire_at) == ("not_due", None, at("2026-11-03T02:00"))


def test_due_slot_within_grace_runs_and_moves_to_the_next_day():
    result = decide("2026-11-03T02:00", "2026-11-03T02:05")
    assert (result.outcome, result.run_slot, result.skipped) == ("run", at("2026-11-03T02:00"), 0)
    assert result.next_fire_at == at("2026-11-04T02:00")


def test_exactly_at_the_grace_limit_still_runs_and_one_second_later_does_not():
    assert decide("2026-11-03T02:00", "2026-11-03T02:10:00").outcome == "run"
    assert decide("2026-11-03T02:00", "2026-11-03T02:10:01").outcome == "skipped_misfire"


def test_skip_policy_drops_all_stale_missed_slots_without_a_burst():
    result = decide("2026-11-03T02:00", "2026-11-06T12:00")  # слоты 3, 4, 5, 6 ноября
    assert (result.outcome, result.run_slot, result.skipped) == ("skipped_misfire", None, 4)
    assert result.next_fire_at == at("2026-11-07T02:00")


def test_run_once_policy_runs_only_the_latest_missed_slot():
    result = decide("2026-11-03T02:00", "2026-11-06T12:00", "run_once")
    assert (result.outcome, result.run_slot, result.skipped) == ("run", at("2026-11-06T02:00"), 3)
    assert result.next_fire_at == at("2026-11-07T02:00")


def test_fresh_latest_slot_runs_even_when_older_ones_were_missed():
    result = decide("2026-11-03T02:00", "2026-11-06T02:03")
    assert (result.outcome, result.run_slot, result.skipped) == ("run", at("2026-11-06T02:00"), 3)


def test_long_downtime_is_bounded():
    spec = s.parse_cron("0 * * * *")
    result = s.decide(spec, UTC, at("2020-01-01T00:00"), "skip", at("2026-11-02T00:30"))
    assert result.skipped == s.MAX_MISSED_SLOTS and result.next_fire_at == at("2026-11-02T01:00")


def test_decision_invariants_over_random_downtimes():
    rng = random.Random(1203)
    spec = s.parse_cron("15 3 * * 1-5")
    for _ in range(300):
        due = at("2026-01-05T03:15") + timedelta(days=rng.randint(0, 200))
        due = s.next_fire(spec, NEW_YORK, due - timedelta(seconds=1))
        now = due + timedelta(seconds=rng.randint(0, 60 * 86400))
        for policy in s.CATCH_UP_POLICIES:
            result = s.decide(spec, NEW_YORK, due, policy, now)
            assert result.next_fire_at > now
            if result.run_slot is not None:
                assert due <= result.run_slot <= now
                assert s.next_fire(spec, NEW_YORK, result.run_slot) > now  # это самый поздний пропущенный момент
            if policy == "run_once":
                assert result.run_slot is not None


# ---------------------------------------------------------------- ключ запуска

def test_slot_audit_id_is_deterministic_unique_per_slot_and_fits_the_column():
    project = "11111111-1111-4111-8111-111111111111"
    first = s.slot_audit_id(project, at("2026-11-03T02:00"))
    assert first == s.slot_audit_id(project, at("2026-11-03T02:00"))
    assert first == f"sched-{project}-20261103T020000Z"
    assert first != s.slot_audit_id(project, at("2026-11-04T02:00"))
    assert first != s.slot_audit_id("22222222-2222-4222-8222-222222222222", at("2026-11-03T02:00"))
    assert len(first) <= 64
    # Один момент в разных поясах даёт один ключ.
    local = datetime(2026, 11, 3, 5, 0, tzinfo=MOSCOW)
    assert s.slot_audit_id(project, local) == first
