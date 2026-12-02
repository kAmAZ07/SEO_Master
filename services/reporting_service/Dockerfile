FROM python:3.11-slim-bookworm@sha256:94a8fee35252d06ab75856f15f12c7bae67b10e8a6da93c7fded82b2610926cd

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

WORKDIR /app

COPY locks/reporting.txt ./requirements.lock
RUN python -m pip install --no-cache-dir --require-hashes --only-binary=:all: -r requirements.lock

COPY services/reporting_service /app/services/reporting_service
COPY services/project_integrations /app/services/project_integrations
COPY services/event_resilience.py /app/services/event_resilience.py
COPY shared/schema_state.py /app/shared/schema_state.py
COPY services/event_envelope.py /app/services/event_envelope.py
COPY services/event_outbox.py /app/services/event_outbox.py
COPY services/event_relay.py /app/services/event_relay.py
COPY services/event_inbox.py /app/services/event_inbox.py
COPY services/event_settings.py /app/services/event_settings.py
COPY services/event_breaker.py /app/services/event_breaker.py
COPY services/event_redaction.py /app/services/event_redaction.py
COPY services/event_metrics.py /app/services/event_metrics.py
COPY services/event_guard.py /app/services/event_guard.py
COPY services/event_failures.py /app/services/event_failures.py
COPY services/event_health.py /app/services/event_health.py
COPY services/event_alerts.py /app/services/event_alerts.py

ENV PYTHONPATH=/app
RUN groupadd --gid 10001 appuser && useradd --uid 10001 --gid appuser --no-create-home appuser
USER appuser
EXPOSE 8003

HEALTHCHECK --interval=30s --timeout=5s --start-period=40s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8003/health', timeout=3).close()"]

CMD ["uvicorn", "services.reporting_service.main:app", "--host", "0.0.0.0", "--port", "8003"]
