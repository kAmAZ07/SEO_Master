

from services.event_health import consume_forever
from services.event_inbox import process_inbox_message
from services.event_resilience import ResilientConsumerConfig
from services.semantic_service.analysis.pipeline import analysis_row, analyze_content
from services.semantic_service.config import settings
from services.semantic_service.db.session import get_session


def _extract_event_payload(message: dict) -> dict:
    payload = message.get("payload")
    if isinstance(payload, dict):
        return payload
    return message


async def _handle_event(session, event: dict) -> None:
    """Эффект в транзакции inbox. Идентификатор анализа выводится из `event_id`: повторная доставка
    не создаёт второй анализ (раньше id был случайным, и дубль размножал строки)."""
    if event.get("event_name") not in (None, "CrawlCompleted"):
        return

    payload = _extract_event_payload(event)
    root_url = payload.get("root_url")
    if not root_url or not isinstance(root_url, str):
        return

    analysis = analyze_content(
        project_id=payload.get("project_id"),
        root_url=root_url,
        audit_id=payload.get("audit_id"),
        analysis_id=payload.get("analysis_id") or f"analysis-{event.get('event_id')}",
        mode=payload.get("mode", "unknown"),
        content_text=payload.get("content_text"),
        pages=payload.get("pages", []),
        serp_top10_texts=payload.get("serp_top10_texts", []),
        reference_corpus=payload.get("reference_corpus", []),
        keywords=payload.get("keywords", []),
    )
    session.add(analysis_row(analysis))


async def maybe_start_crawl_completed_consumer() -> None:
    if not settings.rabbitmq_url:
        return

    config = ResilientConsumerConfig(
        consumer_name="semantic.crawl_completed",
        queue_name="semantic.crawl_completed",
        routing_key="audit.crawl.completed",
        redis_url=settings.redis_url,
    )

    async def process(msg) -> None:
        await process_inbox_message(
            msg,
            config=config,
            session_factory=get_session,
            handler=_handle_event,
            expected_event_names=("CrawlCompleted",),
        )

    await consume_forever(config, settings.rabbitmq_url, process)
