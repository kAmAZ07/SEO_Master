from unittest.mock import AsyncMock

import pytest

from services.semantic_service import main
from tests.fixtures.consumer_lifecycle import check_consumers


@pytest.mark.asyncio
async def test_semantic_owns_consumers_until_shutdown(monkeypatch):
    monkeypatch.setattr(main, "start_relay", lambda *_: (None, None))
    monkeypatch.setattr(main, "stop_relay", AsyncMock())
    await check_consumers(main, monkeypatch, (
        "maybe_start_crawl_completed_consumer",
        "maybe_start_task_created_consumer",
    ))
