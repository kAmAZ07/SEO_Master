"""Границы периодов отчётов (ТЗ §14.1). Модуль чистый: «сегодня» передаётся снаружи.

Все границы в UTC. Период включает `start` с 00:00:00 и заканчивается до 00:00:00 дня после `end`.
Weekly это ISO-неделя (понедельник–воскресенье), monthly это календарный месяц целиком.
"""
from __future__ import annotations

import calendar
from datetime import date, datetime, time, timedelta, timezone

TIMEZONE = "UTC"
BOUNDARIES = "start 00:00:00 inclusive, end+1 day 00:00:00 exclusive"


def _month_end(day: date) -> date:
    return day.replace(day=calendar.monthrange(day.year, day.month)[1])


def last_complete_week(as_of: date) -> tuple[date, date]:
    this_monday = as_of - timedelta(days=as_of.weekday())
    return this_monday - timedelta(days=7), this_monday - timedelta(days=1)


def last_complete_month(as_of: date) -> tuple[date, date]:
    last_day = as_of.replace(day=1) - timedelta(days=1)
    return last_day.replace(day=1), last_day


def validate_weekly(start: date, end: date) -> None:
    if start.weekday() != 0 or end != start + timedelta(days=6):
        raise ValueError("period_not_aligned_weekly")


def validate_monthly(start: date, end: date) -> None:
    if start.day != 1 or end != _month_end(start):
        raise ValueError("period_not_aligned_monthly")


def exclusive_end(end: date) -> datetime:
    return datetime.combine(end + timedelta(days=1), time.min, tzinfo=timezone.utc)


def start_of(start: date) -> datetime:
    return datetime.combine(start, time.min, tzinfo=timezone.utc)


def resolve(report_type: str, start: date | None, end: date | None, as_of: date) -> tuple[date, date]:
    """Период отчёта v1. Без дат берётся последняя завершённая неделя или месяц на `as_of`."""
    if start is None and end is None:
        return last_complete_week(as_of) if report_type == "weekly" else last_complete_month(as_of)
    if start is None or end is None:
        raise ValueError("period_requires_both_dates")
    (validate_weekly if report_type == "weekly" else validate_monthly)(start, end)
    if end >= as_of:
        raise ValueError("period_not_complete")
    return start, end
