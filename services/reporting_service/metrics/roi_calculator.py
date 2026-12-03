"""Прежний ручной расчёт `/reporting/metrics` (DEC-05, ТЗ §14.2).

Нет затрат, нулевые затраты или нет выручки дают `null`, а не 0. Прежняя «HITL-Efficiency» считала долю
автоматических действий и не измеряет эффективность ручного контроля: она называется `automation_share_percent`.
Отчёты v1 считают метрики по `metrics/economics.py`.
"""


def calculate_roi_metrics(cost: float | None, revenue: float | None, hitl_actions: int, automated_actions: int,
                          currency: str | None = None) -> dict:
    known = cost is not None and revenue is not None and cost > 0
    reason = None if known else ("recorded_cost_missing" if cost is None else "recorded_cost_zero" if cost == 0 else "revenue_missing")
    if cost is not None and cost < 0:
        known, reason = False, "recorded_cost_invalid"
    profit = revenue - cost if known else None
    total_actions = max(0, hitl_actions) + max(0, automated_actions)
    share = None if total_actions == 0 else round(max(0, automated_actions) / total_actions * 100.0, 2)
    return {
        "profit": None if profit is None else round(profit, 2),
        "roi_percent": None if not known else round((revenue - cost) / cost * 100.0, 2),
        "cost_efficiency": None if not known else round(revenue / cost, 4),
        "unavailable_reason": reason,
        "currency": currency,
        "automation_share_percent": share,
        "inputs": {"cost": cost, "revenue": revenue, "hitl_actions": hitl_actions, "automated_actions": automated_actions},
    }
