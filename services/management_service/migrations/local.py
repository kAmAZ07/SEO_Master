"""Prepare both migration lines and the constrained local Compose login."""

import os
from pathlib import Path
import re

from alembic import command
from alembic.config import Config
from sqlalchemy import create_engine, pool, text
from sqlalchemy.engine import Connection, URL

from services.management_service.migrations.runner import migrate
from shared.schema_state import require_client_schema


OWNER = "seo_local_owner"
MIGRATOR = "seo_schema_migrator"
RUNTIME = "seo_runtime"
DATABASE = "seo_local"
INITIALIZATION_LOCK = 74219031109013
SCHEMAS = "public, audit_schema, semantic_schema, reporting_schema"
READ_ONLY = (
    "public.alembic_version", "public.management_alembic_version", "public.management_migration_state",
    "public.projects", "public.changelog", "audit_schema.legacy_project_id_map",
    "audit_schema.core_web_vitals", "audit_schema.schema_validations", "audit_schema.backlinks",
    "reporting_schema.gsc_data", "reporting_schema.ga4_data", "reporting_schema.yandex_webmaster_data",
    "reporting_schema.cost_efficiency", "reporting_schema.project_performance",
    "semantic_schema.content_recommendations",
)
APPEND_ONLY = (
    "public.hitl_history", "semantic_schema.recommendation_versions", "semantic_schema.semantic_events",
)
READ_WRITE = (
    "public.users", "public.tasks", "public.hitl_approvals", "public.management_changelog",
    "public.management_outbox", "public.client_keys", "public.deployment_log",
    "public.processed_events", "public.failed_events",
    "audit_schema.workspaces", "audit_schema.workspace_members", "audit_schema.projects",
    "audit_schema.domain_authorizations", "audit_schema.project_integrations",
    "audit_schema.crawl_results", "audit_schema.public_audit_results", "audit_schema.crawls", "audit_schema.pages",
    "semantic_schema.ff_scores", "semantic_schema.eeat_scores", "semantic_schema.semantic_analysis",
    "semantic_schema.content_drafts", "reporting_schema.reports", "reporting_schema.metrics_history",
)
REMOVABLE = (
    "audit_schema.projects", "audit_schema.domain_authorizations", "audit_schema.project_integrations",
    "audit_schema.crawls", "audit_schema.pages", "audit_schema.public_audit_results",
)


def _check_local_database(connection: Connection, expected_database: str, expected_owner: str) -> None:
    if connection.scalar(text(
        "SELECT current_database() = :database AND current_user = :owner AND r.rolsuper "
        "FROM pg_roles r WHERE r.rolname = current_user"
    ), {"database": expected_database, "owner": expected_owner}) is not True:
        raise RuntimeError("LOCAL_SCHEMA_BOOTSTRAP_ACTOR_REQUIRED")
    owner = connection.scalar(text(
        "SELECT pg_get_userbyid(relowner) FROM pg_class WHERE oid=to_regclass('public.alembic_version')"
    ))
    if owner == MIGRATOR:
        return
    empty = connection.scalar(text(
        "SELECT NOT EXISTS (SELECT 1 FROM pg_namespace "
        "WHERE nspname IN ('audit_schema','semantic_schema','reporting_schema')) "
        "AND NOT EXISTS (SELECT 1 FROM pg_class WHERE relnamespace=to_regnamespace('public') "
        "AND relkind IN ('r','p','v','m','S','f'))"
    ))
    if not empty:
        raise RuntimeError("LOCAL_SCHEMA_EXISTING_DATABASE_REQUIRES_REVIEW")


def _ensure_roles(connection: Connection, runtime_password: str) -> None:
    for role, login in ((MIGRATOR, False), (RUNTIME, True)):
        existing = connection.execute(text(
            "SELECT rolcanlogin, rolinherit, rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls "
            "OR EXISTS (SELECT 1 FROM pg_auth_members WHERE member=pg_roles.oid) AS unsafe "
            "FROM pg_roles WHERE rolname=:role"
        ), {"role": role}).one_or_none()
        if existing is not None:
            if existing.rolcanlogin != login or existing.rolinherit or existing.unsafe:
                raise RuntimeError("LOCAL_SCHEMA_EXISTING_ROLE_REQUIRES_REVIEW")
        elif login:
            connection.execute(text(
                f"CREATE ROLE {RUNTIME} LOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD :password"
            ), {"password": runtime_password})
        else:
            connection.exec_driver_sql(f"CREATE ROLE {MIGRATOR} NOLOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE")


def _upgrade_core(connection: Connection, database: str) -> None:
    quoted_database = connection.dialect.identifier_preparer.quote(database)
    connection.exec_driver_sql("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
    connection.exec_driver_sql(f"GRANT CREATE ON DATABASE {quoted_database} TO {MIGRATOR}")
    connection.exec_driver_sql(f"GRANT USAGE, CREATE ON SCHEMA public TO {MIGRATOR}")
    connection.exec_driver_sql(f"SET LOCAL ROLE {MIGRATOR}")
    config = Config()
    root = Path(__file__).resolve().parents[3]
    config.set_main_option("script_location", str(root / "database/migrations").replace("%", "%%"))
    config.attributes["connection"] = connection
    command.upgrade(config, "head")


def _grant_runtime(connection: Connection) -> None:
    connection.exec_driver_sql(f"GRANT USAGE ON SCHEMA {SCHEMAS} TO {RUNTIME}")
    for permissions, tables in (
        ("SELECT", READ_ONLY), ("SELECT, INSERT", APPEND_ONLY),
        ("SELECT, INSERT, UPDATE", READ_WRITE), ("DELETE", REMOVABLE),
    ):
        connection.exec_driver_sql(f"GRANT {permissions} ON TABLE {', '.join(tables)} TO {RUNTIME}")
    # The shared event table is introduced by AL-11's own revision.
    outbox_owner = connection.scalar(text(
        "SELECT pg_get_userbyid(relowner) FROM pg_class WHERE oid=to_regclass('public.event_outbox') AND relkind='r'"
    ))
    if outbox_owner is not None:
        if outbox_owner != MIGRATOR:
            raise RuntimeError("LOCAL_SCHEMA_EVENT_OUTBOX_OWNER_INVALID")
        connection.exec_driver_sql(f"GRANT SELECT, INSERT, UPDATE, DELETE ON public.event_outbox TO {RUNTIME}")
    _require_exact_runtime_grants(connection, ("public.event_outbox",) if outbox_owner is not None else ())
    connection.exec_driver_sql(f"SET LOCAL ROLE {RUNTIME}")
    require_client_schema(connection)


def _require_exact_runtime_grants(connection: Connection, optional: tuple[str, ...]) -> None:
    allowed = {
        "SELECT": READ_ONLY + APPEND_ONLY + READ_WRITE + optional,
        "INSERT": APPEND_ONLY + READ_WRITE + optional,
        "UPDATE": READ_WRITE + optional,
        "DELETE": REMOVABLE + optional,
        "TRUNCATE": (),
        "REFERENCES": (),
        "TRIGGER": (),
    }
    for privilege, tables in allowed.items():
        check_columns = privilege in {"SELECT", "INSERT", "UPDATE", "REFERENCES"}
        exceeds = connection.scalar(text("""
            SELECT EXISTS (
                SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
                WHERE n.nspname = ANY(CAST(:schemas AS text[])) AND c.relkind IN ('r','p','v','m','f')
                AND ((n.nspname || '.' || c.relname <> ALL(CAST(:tables AS text[]))
                      AND (has_table_privilege(:role, c.oid, :privilege)
                           OR (:columns AND has_any_column_privilege(:role, c.oid, :column_privilege))))
                     OR has_table_privilege(:role, c.oid, :grant_option)
                     OR (:columns AND has_any_column_privilege(:role, c.oid, :column_grant_option)))
            )
        """), {"schemas": SCHEMAS.split(", "), "tables": list(tables), "role": RUNTIME,
               "privilege": privilege, "columns": check_columns,
               "column_privilege": privilege if check_columns else "SELECT",
               "grant_option": privilege + " WITH GRANT OPTION",
               "column_grant_option": (privilege if check_columns else "SELECT") + " WITH GRANT OPTION"})
        if exceeds:
            raise RuntimeError("LOCAL_SCHEMA_RUNTIME_GRANTS_EXCEED_POLICY")


def prepare(
    connection: Connection, *, runtime_password: str, expected_database: str, expected_owner: str,
) -> None:
    if (connection.dialect.name != "postgresql" or connection.in_transaction()
            or connection.get_execution_options().get("isolation_level") == "AUTOCOMMIT"
            or getattr(connection.connection.dbapi_connection, "autocommit", False)
            or re.fullmatch(r"[A-Za-z0-9_-]{43}=?", runtime_password) is None):
        raise RuntimeError("LOCAL_SCHEMA_BOOTSTRAP_INPUT_INVALID")
    locked = False
    try:
        with connection.begin():
            _check_local_database(connection, expected_database, expected_owner)
            connection.exec_driver_sql("SET LOCAL lock_timeout = '10s'")
            connection.exec_driver_sql(f"SELECT pg_advisory_lock({INITIALIZATION_LOCK})")
            locked = True
            _check_local_database(connection, expected_database, expected_owner)
            connection.exec_driver_sql("SET LOCAL statement_timeout = '120s'")
            _ensure_roles(connection, runtime_password)
            _upgrade_core(connection, expected_database)
        with connection.begin():
            connection.exec_driver_sql(f"SET ROLE {MIGRATOR}")
        try:
            migrate(connection, expected_role=MIGRATOR)
        finally:
            with connection.begin():
                connection.exec_driver_sql("RESET ROLE")
        with connection.begin():
            _grant_runtime(connection)
    finally:
        if locked:
            with connection.begin():
                connection.exec_driver_sql(f"SELECT pg_advisory_unlock({INITIALIZATION_LOCK})")


def main() -> int:
    engine = None
    runtime_engine = None
    try:
        password = os.environ["LOCAL_POSTGRES_OWNER_PASSWORD"]
        runtime = os.environ["LOCAL_POSTGRES_RUNTIME_PASSWORD"]
        if re.fullmatch(r"[A-Za-z0-9_-]{43}=?", password) is None:
            return 2
        url = URL.create("postgresql", username=OWNER, password=password, host="postgres", port=5432, database=DATABASE)
        engine = create_engine(url, poolclass=pool.NullPool, hide_parameters=True, connect_args={"connect_timeout": 10})
        with engine.connect() as connection:
            prepare(connection, runtime_password=runtime, expected_database=DATABASE, expected_owner=OWNER)
        runtime_engine = create_engine(url.set(username=RUNTIME, password=runtime), poolclass=pool.NullPool,
                                       hide_parameters=True, connect_args={"connect_timeout": 10})
        with runtime_engine.connect() as connection:
            require_client_schema(connection)
        print("LOCAL_DATABASE_READY")
        return 0
    except Exception:
        print("LOCAL_DATABASE_MIGRATION_FAILED")
        return 2
    finally:
        if runtime_engine is not None:
            runtime_engine.dispose()
        if engine is not None:
            engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
