import pytest

from services.reporting_service import main
from tests.fixtures.consumer_lifecycle import check_consumers


@pytest.mark.asyncio
async def test_reporting_owns_consumer_until_shutdown(monkeypatch):
    await check_consumers(main, monkeypatch, ("maybe_start_ffscore_consumer",))
