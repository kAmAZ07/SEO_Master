import asyncio
from datetime import datetime, timezone
import aio_pika
from sqlalchemy import select

from services.reporting_service.config import settings
from services.reporting_service.db.session import get_session
from services.reporting_service.db.models import MetricsHistoryRow
from services.reporting_service.events.score_metrics import score_metrics
from services.event_resilience import (
    ResilientConsumerConfig,
    declare_resilient_queue,
    process_resilient_message,
)


async def _handle_event(event: dict) -> None:
    if (event.get("event_name") or event.get("event_type")) != "FFScoreRecalculated":
        return

    payload = event.get("payload") if isinstance(event.get("payload"), dict) else event
    project_id = payload.get("project_id")
    root_url = payload.get("root_url") or ""
    event_id = event.get("event_id")
    if not event_id:
        raise ValueError("event_id is required for FFScoreRecalculated processing")

    metric_id = str(event_id)
    metrics = score_metrics(payload, metric_id)

    async with get_session() as session:
        existing = await session.execute(select(MetricsHistoryRow).where(MetricsHistoryRow.metric_id == metric_id))
        if existing.scalar_one_or_none() is not None:
            return
        session.add(
            MetricsHistoryRow(
                metric_id=metric_id,
                project_id=project_id,
                root_url=root_url,
                created_at=datetime.now(timezone.utc),
                metrics=metrics,
            )
        )
        await session.commit()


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
                await process_resilient_message(
                    msg,
                    config=config,
                    session_factory=get_session,
                    handler=_handle_event,
                    expected_event_names=("FFScoreRecalculated",),
                )
                await asyncio.sleep(0)
