"""event_outbox: общий outbox событий TaskCreated, CrawlCompleted, FFScoreRecalculated (AL-11)

Revision ID: 20261130_001_event_outbox
Revises: 20261110_001_legacy_map_unproven
Create Date: 2026-11-30 00:00:00.000000

Зачем. Раньше эти три события отправлялись в RabbitMQ прямо из кода сервиса уже после коммита
бизнес-данных: падение между коммитом и отправкой теряло событие (ТЗ §15.1). Теперь событие пишется
в эту таблицу в той же транзакции, что и бизнес-запись, а relay отправляет его с подтверждением
брокера и повторяет один и тот же `event_id`.

Таблица. `event_id` — первичный ключ и идентификатор сообщения. Уникальность
`(event_type, aggregate_id, aggregate_version)` не даёт записать одно и то же бизнес-событие дважды
при повторе операции. Конверт, маршрут и тип неизменяемы (триггер), меняются только поля доставки.
`status`: `pending` → `leased` (relay держит lease) → `published`. Ошибка отправки возвращает
строку в `pending` с отложенным `available_at`.

Откат удаляет таблицу и отказывается это делать, пока в ней есть неотправленные события.
"""
import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "20261130_001_event_outbox"
down_revision = "20261110_001_legacy_map_unproven"
branch_labels = None
depends_on = None

TABLE = "event_outbox"
GUARD_FUNCTION = "public.protect_event_outbox_envelope"
GUARD_TRIGGER = "event_outbox_envelope_immutable"


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("event_id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("producer", sa.String(64), nullable=False),
        sa.Column("event_type", sa.String(64), nullable=False),
        sa.Column("routing_key", sa.String(255), nullable=False),
        sa.Column("aggregate_id", sa.String(255), nullable=False),
        sa.Column("aggregate_version", sa.Integer, nullable=False),
        sa.Column("project_id", sa.String(128), nullable=True),
        sa.Column("envelope", postgresql.JSONB, nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="pending"),
        sa.Column("attempts", sa.Integer, nullable=False, server_default="0"),
        sa.Column("available_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("NOW()")),
        sa.Column("lease_token", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("published_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("error_code", sa.String(64), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("NOW()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("NOW()")),
        sa.UniqueConstraint("event_type", "aggregate_id", "aggregate_version", name="uq_event_outbox_aggregate"),
        sa.CheckConstraint("status IN ('pending','leased','published')", name="ck_event_outbox_status"),
        sa.CheckConstraint("attempts >= 0 AND aggregate_version >= 1", name="ck_event_outbox_counters"),
        sa.CheckConstraint("(status = 'published') = (published_at IS NOT NULL)", name="ck_event_outbox_published"),
        sa.CheckConstraint(
            "(status = 'leased') = (lease_token IS NOT NULL AND lease_expires_at IS NOT NULL)",
            name="ck_event_outbox_lease",
        ),
        schema="public",
    )
    op.create_index("idx_event_outbox_delivery", TABLE, ["status", "available_at"], schema="public")
    op.create_index("idx_event_outbox_producer", TABLE, ["producer", "created_at"], schema="public")
    op.execute(f"""CREATE FUNCTION {GUARD_FUNCTION}() RETURNS trigger LANGUAGE plpgsql AS $$
    BEGIN
      IF NEW.event_id IS DISTINCT FROM OLD.event_id OR NEW.event_type IS DISTINCT FROM OLD.event_type
        OR NEW.routing_key IS DISTINCT FROM OLD.routing_key OR NEW.aggregate_id IS DISTINCT FROM OLD.aggregate_id
        OR NEW.aggregate_version IS DISTINCT FROM OLD.aggregate_version
        OR NEW.envelope IS DISTINCT FROM OLD.envelope OR NEW.created_at IS DISTINCT FROM OLD.created_at THEN
        RAISE EXCEPTION 'EVENT_OUTBOX_ENVELOPE_IMMUTABLE';
      END IF;
      RETURN NEW;
    END; $$""")
    op.execute(f"""CREATE TRIGGER {GUARD_TRIGGER} BEFORE UPDATE ON public.{TABLE}
    FOR EACH ROW EXECUTE FUNCTION {GUARD_FUNCTION}()""")
    op.execute(f"""CREATE TRIGGER update_{TABLE}_updated_at BEFORE UPDATE ON public.{TABLE}
    FOR EACH ROW EXECUTE FUNCTION update_updated_at_column()""")


def downgrade() -> None:
    if op.get_bind().scalar(sa.text(f"SELECT EXISTS(SELECT 1 FROM public.{TABLE} WHERE status <> 'published')")):
        raise RuntimeError("EVENT_OUTBOX_DOWNGRADE_WOULD_LOSE_EVENTS")
    op.drop_table(TABLE, schema="public")
    op.execute(f"DROP FUNCTION {GUARD_FUNCTION}()")
