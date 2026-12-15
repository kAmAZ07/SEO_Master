"""Verify the generated Gateway schema inside the isolated API test snapshot."""

import hashlib
import importlib
import json
import os
from pathlib import Path
from typing import Any
from urllib.parse import unquote


METHODS = frozenset({"get", "put", "post", "delete", "options", "head", "patch", "trace"})
TEST_KEYS = ("INTERNAL_API_KEY", "JWT_SECRET_KEY", "MASTER_ENCRYPTION_KEY", "RABBITMQ_PASSWORD")


def _check_references(root: dict[str, Any], value: object) -> None:
    if isinstance(value, list):
        for item in value:
            _check_references(root, item)
    if not isinstance(value, dict):
        return
    for key, child in value.items():
        if key == "$ref":
            if not isinstance(child, str) or not child.startswith("#/"):
                raise ValueError("openapi_local_reference_required")
            target: Any = root
            for part in unquote(child[2:]).split("/"):
                token = part.replace("~1", "/").replace("~0", "~")
                if isinstance(target, dict) and token in target:
                    target = target[token]
                elif (isinstance(target, list) and token.isascii() and token.isdecimal()
                      and str(int(token)) == token and int(token) < len(target)):
                    target = target[int(token)]
                else:
                    raise ValueError("openapi_unresolved_reference")
        else:
            _check_references(root, child)


def render(spec: dict[str, Any], secrets: tuple[str, ...]) -> bytes:
    paths = spec.get("paths")
    if not isinstance(paths, dict) or not str(spec.get("openapi")).startswith("3."):
        raise ValueError("openapi_invalid_schema")
    ids: set[str] = set()
    for path in paths.values():
        if not isinstance(path, dict):
            raise ValueError("openapi_invalid_path")
        for method in METHODS.intersection(path):
            operation = path[method]
            name = operation.get("operationId") if isinstance(operation, dict) else None
            if not isinstance(name, str) or not name.strip() or name in ids:
                raise ValueError("openapi_invalid_operation_id")
            ids.add(name)
    if not ids:
        raise ValueError("openapi_no_operations")
    _check_references(spec, spec)
    data = json.dumps(spec, ensure_ascii=False, sort_keys=True, indent=2, allow_nan=False) + "\n"
    if any(secret and secret in data for secret in secrets):
        raise ValueError("openapi_fixture_secret")
    return data.encode("utf-8")


def main() -> None:
    # Import only in the worker after the caller has isolated cwd, HOME and credentials.
    if os.environ.get("ENVIRONMENT") != "test":
        raise RuntimeError("openapi_test_environment_required")
    secrets = tuple(os.environ[key] for key in TEST_KEYS)
    app = importlib.import_module("services.api_gateway.main").app
    data = render(app.openapi(), secrets)
    with Path("gateway.openapi.json").open("xb") as stream:
        stream.write(data)
    print("Gateway OpenAPI SHA-256", hashlib.sha256(data).hexdigest())


if __name__ == "__main__":
    main()
