"""crawl_schedules: расписание плановых полных обходов проекта (AL-12, ТЗ §7.2)

Revision ID: 20261203_001_crawl_schedules
Revises: 20261130_001_event_outbox
Create Date: 2026-12-03 00:00:00.000000

Зачем. Плановый обход нельзя держать в памяти процесса или в глобальном cron: после перезапуска
расписание пропало бы молча, а два экземпляра сервиса запустили бы обход дважды. Здесь хранится
одно расписание на проект: cron-выражение, часовой пояс, политика догона пропущенных запусков и
ближайший момент запуска. Строка блокируется на время тика (`FOR UPDATE SKIP LOCKED`), поэтому один
проект обрабатывает один экземпляр сервиса; уникальность запуска даёт первичный ключ `crawl_results`
(`audit_id` строится из проекта и момента расписания).

Откат удаляет таблицу вместе с настройками расписаний, уже созданные обходы остаются.
"""
import sqlalchemy as sa
from alembic import op

revision = "20261203_001_crawl_schedules"
down_revision = "20261130_001_event_outbox"
branch_labels = None
depends_on = None

TABLE = "crawl_schedules"


def upgrade() -> None:
    op.create_table(
        TABLE,
        sa.Column("project_id", sa.String(36), primary_key=True),
        sa.Column("cron", sa.String(64), nullable=False),
        sa.Column("timezone", sa.String(64), nullable=False, server_default="UTC"),
        sa.Column("enabled", sa.Boolean, nullable=False, server_default=sa.text("true")),
        sa.Column("catch_up", sa.String(16), nullable=False, server_default="skip"),
        sa.Column("next_fire_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_slot", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_outcome", sa.String(48), nullable=True),
        sa.Column("last_audit_id", sa.String(96), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("NOW()")),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("NOW()")),
        sa.ForeignKeyConstraint(["project_id"], ["audit_schema.projects.id"], ondelete="CASCADE",
                                name="fk_crawl_schedules_project"),
        sa.CheckConstraint("catch_up IN ('skip', 'run_once')", name="ck_crawl_schedules_catch_up"),
        sa.CheckConstraint("length(cron) > 0 AND length(timezone) > 0", name="ck_crawl_schedules_text"),
        schema="audit_schema",
    )
    op.create_index("idx_crawl_schedules_due", TABLE, ["enabled", "next_fire_at"], schema="audit_schema")
    op.execute(f"""CREATE TRIGGER update_{TABLE}_updated_at BEFORE UPDATE ON audit_schema.{TABLE}
    FOR EACH ROW EXECUTE FUNCTION update_updated_at_column()""")


def downgrade() -> None:
    op.drop_table(TABLE, schema="audit_schema")
