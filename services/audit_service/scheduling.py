"""Расписание плановых обходов: cron, часовой пояс, догон пропущенных запусков (ТЗ §7.2, AL-12).

Модуль чистый: «сейчас» и часовой пояс передаются снаружи, базы и сети здесь нет.

Правила.
- Cron из пяти полей: минута, час, день месяца, месяц, день недели. Допустимы `*`, число, диапазон `a-b`,
  шаг `*/n` и `a-b/n`, списки через запятую, имена месяцев и дней недели. Если ограничены и день месяца,
  и день недели, подходит любой из них (как в классическом cron).
- Время считается в часовом поясе расписания. Несуществующее местное время (переход на летнее время)
  сдвигается вперёд на длину пропуска, неоднозначное (возврат часов) срабатывает один раз, по первому
  вхождению. Два местных времени, давших один и тот же момент, дают один запуск.
- Не чаще одного запуска в час: полный обход может идти до 30 минут и не должен накладываться на следующий.
- Пропущенные запуски (сервис был остановлен): политика `skip` пропускает всё, что старше `MISFIRE_GRACE_SECONDS`,
  политика `run_once` запускает один обход за самый поздний пропущенный момент. Лавины из всех пропущенных
  запусков не бывает ни при какой политике.
"""
from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

UTC = timezone.utc
CATCH_UP_POLICIES = ("skip", "run_once")
MISFIRE_GRACE_SECONDS = 600.0
MIN_INTERVAL_SECONDS = 3600.0
MAX_MISSED_SLOTS = 10_000
_SEARCH_DAYS = 366 * 8
_VALIDATION_SLOTS = 12

_MONTHS = {name: number for number, name in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), start=1)}
_WEEKDAYS = {name: number for number, name in enumerate(("sun", "mon", "tue", "wed", "thu", "fri", "sat"))}
_ZONE_NAME = re.compile(r"^[A-Za-z0-9_+\-/]{1,64}$")
ZoneResolver = Callable[[str], tzinfo]


class ScheduleError(ValueError):
    """Расписание нельзя принять. `str(error)` это стабильный код причины, без текста пользователя."""


@dataclass(frozen=True)
class CronSpec:
    minutes: frozenset[int]
    hours: frozenset[int]
    days: frozenset[int]
    months: frozenset[int]
    weekdays: frozenset[int]  # 0 = воскресенье
    days_any: bool
    weekdays_any: bool

    def day_matches(self, day: date) -> bool:
        if day.month not in self.months:
            return False
        by_day, by_weekday = day.day in self.days, (day.weekday() + 1) % 7 in self.weekdays
        if self.days_any and self.weekdays_any:
            return True
        if self.days_any:
            return by_weekday
        if self.weekdays_any:
            return by_day
        return by_day or by_weekday


def _number(token: str, names: dict[str, int], low: int, high: int) -> int:
    value = names.get(token.lower()) if token.isalpha() else (int(token) if token.isdigit() and len(token) <= 3 else None)
    if value is None or not low <= value <= high:
        raise ScheduleError("cron_invalid")
    return value


def _field(text: str, low: int, high: int, names: dict[str, int] | None = None) -> tuple[frozenset[int], bool]:
    """Значения поля и признак «любое значение» (`*` без шага)."""
    names = names or {}
    values: set[int] = set()
    if not text or len(text) > 64:
        raise ScheduleError("cron_invalid")
    for part in text.split(","):
        body, _, step_text = part.partition("/")
        if "/" in part and not (step_text.isdigit() and 0 < int(step_text) <= high):
            raise ScheduleError("cron_invalid")
        step = int(step_text) if step_text else 1
        if body == "*":
            first, last = low, high
        elif "-" in body:
            left, _, right = body.partition("-")
            first, last = _number(left, names, low, high), _number(right, names, low, high)
            if first > last:
                raise ScheduleError("cron_invalid")
        else:
            if step_text:
                raise ScheduleError("cron_invalid")
            first = last = _number(body, names, low, high)
        values.update(range(first, last + 1, step))
    return frozenset(values), text == "*"


def parse_cron(expression: object) -> CronSpec:
    if not isinstance(expression, str):
        raise ScheduleError("cron_invalid")
    parts = expression.split()
    if len(parts) != 5:
        raise ScheduleError("cron_invalid")
    minutes, _ = _field(parts[0], 0, 59)
    hours, _ = _field(parts[1], 0, 23)
    days, days_any = _field(parts[2], 1, 31)
    months, _ = _field(parts[3], 1, 12, _MONTHS)
    weekdays, weekdays_any = _field(parts[4], 0, 7, _WEEKDAYS)
    return CronSpec(minutes, hours, days, months, frozenset(day % 7 for day in weekdays), days_any, weekdays_any)


def load_zone(name: object, resolver: ZoneResolver = ZoneInfo) -> tzinfo:
    """Часовой пояс по имени IANA. `UTC` не требует базы часовых поясов."""
    if not isinstance(name, str) or not _ZONE_NAME.match(name):
        raise ScheduleError("timezone_invalid")
    if name in ("UTC", "Etc/UTC"):
        return UTC
    try:
        return resolver(name)
    except (ZoneInfoNotFoundError, ValueError, OSError, KeyError):
        raise ScheduleError("timezone_unknown") from None


def next_fire(spec: CronSpec, zone: tzinfo, after: datetime) -> datetime:
    """Ближайший момент строго позже `after` (UTC)."""
    if after.tzinfo is None:
        raise ValueError("after must be timezone-aware")
    start = after.astimezone(zone).date() - timedelta(days=1)
    for offset in range(_SEARCH_DAYS):
        day = start + timedelta(days=offset)
        if not spec.day_matches(day):
            continue
        found = [moment for hour in sorted(spec.hours) for minute in sorted(spec.minutes)
                 if (moment := datetime(day.year, day.month, day.day, hour, minute, tzinfo=zone).astimezone(UTC)) > after]
        if found:
            return min(found)
    raise ScheduleError("cron_never_fires")


def validate_schedule(cron: object, timezone_name: object, catch_up: object, now: datetime,
                      resolver: ZoneResolver = ZoneInfo) -> tuple[CronSpec, tzinfo]:
    """Проверяет расписание целиком: выражение, пояс, политику и минимальный интервал между запусками."""
    spec, zone = parse_cron(cron), load_zone(timezone_name, resolver)
    if catch_up not in CATCH_UP_POLICIES:
        raise ScheduleError("catch_up_invalid")
    moments = [now]
    for _ in range(_VALIDATION_SLOTS):
        moments.append(next_fire(spec, zone, moments[-1]))
    if any((b - a).total_seconds() < MIN_INTERVAL_SECONDS for a, b in zip(moments[1:], moments[2:])):
        raise ScheduleError("interval_too_short")
    return spec, zone


@dataclass(frozen=True)
class Decision:
    """Итог тика для одного расписания. `run_slot` пуст, если запускать нечего."""

    outcome: str  # not_due | run | skipped_misfire
    run_slot: datetime | None
    skipped: int
    next_fire_at: datetime


def decide(spec: CronSpec, zone: tzinfo, due_at: datetime, catch_up: str, now: datetime,
           grace: float = MISFIRE_GRACE_SECONDS) -> Decision:
    """Что делать с расписанием, чей ближайший момент `due_at`. Всегда сдвигает следующий момент в будущее."""
    if now < due_at:
        return Decision("not_due", None, 0, due_at)
    missed = [due_at]
    while len(missed) < MAX_MISSED_SLOTS:
        following = next_fire(spec, zone, missed[-1])
        if following > now:
            break
        missed.append(following)
    upcoming = next_fire(spec, zone, now)
    latest = missed[-1]
    if (now - latest).total_seconds() <= grace or catch_up == "run_once":
        return Decision("run", latest, len(missed) - 1, upcoming)
    return Decision("skipped_misfire", None, len(missed), upcoming)


def slot_audit_id(project_id: str, slot: datetime) -> str:
    """Ключ уникального запуска: один проект и один момент расписания дают один и тот же `audit_id`."""
    return f"sched-{project_id}-{slot.astimezone(UTC):%Y%m%dT%H%M%SZ}"
