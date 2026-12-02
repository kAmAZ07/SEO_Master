"""AL-16: доставка алерта по настоящему HTTP на loopback (в unit-тестах транспорт подменён)."""
import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from services.event_alerts import AlertManager
from services.event_health import HealthRegistry
from services.event_metrics import METRICS
from services.event_settings import AlertSettings


def receiver(status):
    received = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            received.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(status)
            self.end_headers()

        def log_message(self, *_a):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, received


@pytest.mark.parametrize("status,result", [(200, "sent"), (500, "failed")])
def test_alert_over_real_http(status, result):
    METRICS.reset()
    server, received = receiver(status)
    try:
        registry = HealthRegistry()
        registry.mark("c", False, "down")
        settings = AlertSettings(webhook_url=f"http://127.0.0.1:{server.server_port}/hook")
        asyncio.run(AlertManager(settings, registry=registry).check())
    finally:
        server.shutdown()
        server.server_close()
    assert received and received[0]["rule"] == "consumer_down"
    assert METRICS.value("event_alerts_total", {"rule": "consumer_down", "result": result}) == 1
