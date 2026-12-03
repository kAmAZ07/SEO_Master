"""CSV отчётов v1: фиксированные колонки, UTF-8 без BOM, все ячейки в кавычках, CRLF (ТЗ §14.1)."""
from __future__ import annotations

import csv
import io
import re
from typing import Mapping, Sequence

from services.reporting_service.exporters.csv_exporter import _csv_cell

_PLAIN_NUMBER = re.compile(r"^-?\d+(\.\d+)?$")
_NUMERIC_COLUMNS = frozenset({"value", "numerator", "denominator", "coverage", "attempts"})


def _cell(column: str, value: str) -> object:
    """Отрицательные числа остаются числами, любой другой текст с формульным началом экранируется."""
    if column in _NUMERIC_COLUMNS and _PLAIN_NUMBER.match(value):
        return value
    return _csv_cell(value)


def render_table(columns: Sequence[str], rows: Sequence[Mapping[str, str]]) -> bytes:
    buf = io.StringIO(newline="")
    writer = csv.writer(buf, quoting=csv.QUOTE_ALL, lineterminator="\r\n")
    writer.writerow(columns)
    for row in rows:
        writer.writerow(_cell(column, str(row.get(column, ""))) for column in columns)
    return buf.getvalue().encode("utf-8")
