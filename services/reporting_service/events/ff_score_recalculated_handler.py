import asyncio
from datetime import datetime, timezone
import aio_pika
from sqlalchemy import select

from services.reporting_service.config import settings
from services.reporting_service.db.session import get_session
from services.reporting_service.db.models import MetricsHistoryRow
from services.reporting_service.events.score_metrics import score_metrics
from services.event_inbox import process_inbox_message
from services.event_resilience import ResilientConsumerConfig, declare_resilient_queue


def _occurred_at(event: dict) -> datetime:
    """Момент пересчёта из конверта. Порядок истории не должен зависеть от порядка доставки."""
    value = event.get("occurred_at") or event.get("produced_at")
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return datetime.now(timezone.utc)
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


async def _handle_event(session, event: dict) -> None:
    """Эффект в транзакции inbox: запись истории и отметка о доставке фиксируются вместе."""
    if (event.get("event_name") or event.get("event_type")) != "FFScoreRecalculated":
        return

    payload = event.get("payload") if isinstance(event.get("payload"), dict) else event
    event_id = event.get("event_id")
    if not event_id:
        raise ValueError("event_id is required for FFScoreRecalculated processing")

    metric_id = str(event_id)
    metrics = score_metrics(payload, metric_id)
    existing = await session.execute(select(MetricsHistoryRow).where(MetricsHistoryRow.metric_id == metric_id))
    if existing.scalar_one_or_none() is not None:
        return
    session.add(
        MetricsHistoryRow(
            metric_id=metric_id,
            project_id=payload.get("project_id"),
            root_url=payload.get("root_url") or "",
            created_at=_occurred_at(event),
            metrics=metrics,
        )
    )


async def maybe_start_ffscore_consumer() -> None:
    if not settings.rabbitmq_url:
        return

    try:
        conn = await aio_pika.connect_robust(settings.rabbitmq_url)
    except Exception:
        return

    async with conn:
        ch = await conn.channel()
        config = ResilientConsumerConfig(
            consumer_name="reporting.ffscore_recalculated",
            queue_name="reporting.ffscore_recalculated",
            routing_key="semantic.ffscore.recalculated",
            redis_url=settings.redis_url,
        )
        q = await declare_resilient_queue(ch, config)

        async with q.iterator() as it:
            async for msg in it:
                await process_inbox_message(
                    msg,
                    config=config,
                    session_factory=get_session,
                    handler=_handle_event,
                    expected_event_names=("FFScoreRecalculated",),
                )
                await asyncio.sleep(0)
