"""Охрана раскладки защищённых маршрутов API Gateway.

После разделения `protected_routes.py` на модули по доменам набор путей и методов
не должен измениться. Тест проверяет, что все прежние операции на месте. Новые
маршруты добавлять можно, удалять и переименовывать нельзя без отдельного решения.
"""
import os

import pytest

os.environ.setdefault("DATABASE_URL", "postgresql+psycopg://user:password@localhost:5432/test")
os.environ.setdefault("REDIS_URL", "redis://localhost:6379/0")
os.environ.setdefault("JWT_SECRET_KEY", "test-secret-key-for-unit-tests-only-0123456789")
os.environ.setdefault("INTERNAL_API_KEY", "test-internal-key-0123456789")

EXPECTED_OPERATIONS = [
    ("DELETE", "/api/keywords/tracked/{keyword_id}"),
    ("DELETE", "/api/projects/{project_id}"),
    ("GET", "/api/audit/history"),
    ("GET", "/api/audit/status/{uid}"),
    ("GET", "/api/auth/me"),
    ("GET", "/api/backlinks"),
    ("GET", "/api/content/optimized"),
    ("GET", "/api/dashboard"),
    ("GET", "/api/dashboard/stats"),
    ("GET", "/api/hitl/tasks"),
    ("GET", "/api/hitl/tasks/{task_id}"),
    ("GET", "/api/keywords/tracked"),
    ("GET", "/api/me"),
    ("GET", "/api/projects"),
    ("GET", "/api/projects/{project_id}"),
    ("GET", "/api/projects/{project_id}/backlinks"),
    ("GET", "/api/projects/{project_id}/content/optimized"),
    ("GET", "/api/projects/{project_id}/reports/{report_id}/csv"),
    ("GET", "/api/projects/{project_id}/reports/{report_id}/manifest"),
    ("GET", "/api/tasks"),
    ("PATCH", "/api/auth/profile"),
    ("POST", "/api/audit/full"),
    ("POST", "/api/auth/change-password"),
    ("POST", "/api/auth/login"),
    ("POST", "/api/auth/logout"),
    ("POST", "/api/auth/refresh"),
    ("POST", "/api/auth/register"),
    ("POST", "/api/outbound-links/analyze"),
    ("POST", "/api/content/analyze"),
    ("POST", "/api/hitl/approve/{task_id}"),
    ("POST", "/api/hitl/reject/{task_id}"),
    ("POST", "/api/hitl/tasks/{task_id}/approve"),
    ("POST", "/api/hitl/tasks/{task_id}/reject"),
    ("POST", "/api/keywords/search"),
    ("POST", "/api/keywords/tracked"),
    ("POST", "/api/projects"),
    ("POST", "/api/projects/{project_id}/reports"),
]


@pytest.fixture(scope="module")
def operations():
    from services.api_gateway.main import app

    spec = app.openapi()
    return {(method.upper(), path) for path, item in spec["paths"].items() for method in item}


@pytest.mark.parametrize("method,path", EXPECTED_OPERATIONS)
def test_protected_operation_is_still_registered(operations, method, path):
    assert (method, path) in operations


def test_hitl_openapi_requires_bearer_and_exact_command_references():
    from services.api_gateway.main import app

    spec = app.openapi()
    components = spec["components"]
    bearer = components["securitySchemes"]["HTTPBearer"]
    assert (bearer["type"], bearer["scheme"]) == ("http", "bearer")
    task = "/api/hitl/tasks/{task_id}"
    execution = task + "/executions/{operation_id}"
    decision = {"approval_id", "recommendation_version_id", "content_hash"}
    for path, required, optional in (
        ("/api/projects/{project_id}/tasks/{task_id}/wordpress-preview",
         {"field", "text", "entity_kind", "entity_id"}, {"destination_url", "destination_id"}),
        (task + "/approve", decision, {"comment"}),
        (task + "/reject", decision, {"comment"}),
        (task + "/revoke", decision, {"comment"}),
        (task + "/apply", decision | {"task_id", "operation_id"}, set()),
        (execution + "/rollback", {"operation_id", "reason"}, set()),
    ):
        operation = spec["paths"][path]["post"]
        assert operation["security"] == [{"HTTPBearer": []}]
        body = operation["requestBody"]
        assert body["required"] is True
        ref = body["content"]["application/json"]["schema"]["$ref"]
        schema = components["schemas"][ref.removeprefix("#/components/schemas/")]
        assert schema["additionalProperties"] is False
        assert set(schema["required"]) == required
        assert set(schema["properties"]) == required | optional
    for method, path in (("get", task), ("get", task + "/history"), ("get", execution),
                         ("post", execution + "/cancel")):
        operation = spec["paths"][path][method]
        assert operation["security"] == [{"HTTPBearer": []}]
        assert "requestBody" not in operation


def test_protected_routes_are_split_by_domain():
    import importlib

    for name in (
        "auth", "dashboard", "projects", "audit", "hitl", "backlinks", "content", "keywords", "reports",
    ):
        module = importlib.import_module(f"services.api_gateway.routes.protected.{name}_routes")
        assert module.router.routes, f"{name}_routes не содержит маршрутов"
