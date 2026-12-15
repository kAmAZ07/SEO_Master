"""Offline Gateway schema and export guarantees."""

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from scripts import backend, gateway_schema


class GatewaySchemaTests(unittest.TestCase):
    def test_deterministic_utf8_and_local_pointer(self) -> None:
        spec = {
            "paths": {"/": {"get": {"operationId": "read"}}},
            "openapi": "3.1.0",
            "x-a/b~": [{"description": "Схема"}],
            "extra": [{"$ref": "#/x-a~1b~0/0"}],
        }
        data = gateway_schema.render(spec, ())
        self.assertEqual(data, gateway_schema.render(dict(reversed(spec.items())), ()))
        self.assertEqual(json.loads(data), spec)
        self.assertIn("Схема".encode(), data)
        self.assertTrue(data.endswith(b"\n"))
        self.assertNotIn(b"\r", data)

    def test_rejects_external_missing_and_invalid_list_references(self) -> None:
        for ref in ("other.json", "#/missing", "#/items/-1", "#/items/00", "#/items/1"):
            with self.subTest(ref=ref), self.assertRaisesRegex(ValueError, "reference"):
                gateway_schema.render({
                    "openapi": "3.1.0",
                    "paths": {"/": {"get": {"operationId": "read"}}},
                    "items": [{"$ref": ref}],
                }, ())

    def test_rejects_empty_missing_and_duplicate_operation_ids(self) -> None:
        for path in ({}, {"get": {}}, {"get": {"operationId": " "}},
                     {"get": {"operationId": "a"}, "post": {"operationId": "a"}}):
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, "operation"):
                gateway_schema.render({"openapi": "3.1.0", "paths": {"/": path}}, ())

    def test_secret_is_not_echoed(self) -> None:
        with self.assertRaisesRegex(ValueError, "^openapi_fixture_secret$"):
            gateway_schema.render({
                "openapi": "3.1.0",
                "paths": {"/": {"get": {"operationId": "read"}}},
                "example": "private-fixture",
            }, ("private-fixture",))

    def test_refuses_runtime_environment_before_importing_app(self) -> None:
        with patch.dict(os.environ, {"ENVIRONMENT": "production"}), self.assertRaisesRegex(
            RuntimeError, "test_environment_required",
        ):
            gateway_schema.main()

    def test_export_never_overwrites_or_publishes_partial_data(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source"
            destination = Path(directory) / "schema.json"
            with self.assertRaises(FileNotFoundError):
                backend.export_schema(source, destination)
            self.assertFalse(destination.exists())
            source.write_bytes(b"first")
            backend.export_schema(source, destination)
            source.write_bytes(b"second")
            with self.assertRaises(FileExistsError):
                backend.export_schema(source, destination)
            self.assertEqual(destination.read_bytes(), b"first")
            self.assertEqual(set(Path(directory).iterdir()), {source, destination})

    def test_export_only_for_api(self) -> None:
        with patch("sys.argv", ["backend", "check", "client", "--openapi", "out.json"]), \
                patch("sys.stderr"), self.assertRaises(SystemExit) as error:
            backend.main()
        self.assertEqual(error.exception.code, 2)
