"""Assemble an offline deployment inventory from Git, a signed ZIP and registry references."""

import argparse
import ast
from pathlib import Path
import re
import subprocess
import sys

import yaml

from scripts.image_checks import ImageService
from scripts.plugin_package import ROOT, committed_payload, git_bytes
from shared.plugin_package import canonical, read_package_file, sha256, trust_keys, verify_package


def image_references(entries: list[str]) -> dict[str, str]:
    images: dict[str, str] = {}
    for entry in entries:
        name, _, ref = entry.partition("=")
        if name in images or not re.fullmatch(
            r"[a-z0-9]+(?:[.-][a-z0-9]+)*(?::[0-9]{1,5})?"
            r"(?:/[a-z0-9]+(?:[._-][a-z0-9]+)*)+@sha256:[0-9a-f]{64}", ref
        ):
            raise ValueError("invalid_image_reference")
        images[name] = ref
    if images.keys() != {service.value for service in ImageService}:
        raise ValueError("invalid_service_set")
    return images


def schema_heads(source: bytes) -> dict[str, str]:
    # Inspect the selected commit without executing application code from it.
    heads: dict[str, str] = {}
    for node in ast.parse(source).body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1:
            target = node.targets[0]
            if isinstance(target, ast.Name) and target.id in {"CORE_HEAD", "MANAGEMENT_HEAD"}:
                value = ast.literal_eval(node.value)
                if target.id in heads or not isinstance(value, str) or not re.fullmatch("[a-z0-9_]+", value):
                    raise ValueError("invalid_schema_version")
                heads[target.id] = value
    if len(heads) != 2:
        raise ValueError("missing_schema_version")
    return heads


def assemble(revision: str, package: bytes, trusted: dict[str, bytes], entries: list[str]) -> bytes:
    images = image_references(entries)
    verified = verify_package(package, trusted)
    commit, payload = committed_payload(ROOT, revision)
    if verified.source_commit != commit or any(verified.files[name] != data for name, data in payload.items()):
        raise ValueError("plugin_source_mismatch")

    def blob(path: str) -> bytes:
        return git_bytes(ROOT, "cat-file", "blob", f"{commit}:{path}")

    compose = blob("docker-compose.yml")
    services = yaml.safe_load(compose)["services"]
    for name in ("management-worker", "management-beat"):
        if services[name]["build"] != services["management-web"]["build"]:
            raise ValueError("management_build_mismatch")
        images[name] = images["management-web"]
    for name in ("postgres", "redis", "rabbitmq"):
        ref = services[name]["image"]
        if not isinstance(ref, str) or not re.fullmatch(r"[a-z0-9._:/-]+@sha256:[a-f0-9]{64}", ref):
            raise ValueError("infrastructure_digest_required")
        images[name] = ref
    if images.keys() != services.keys():
        raise ValueError("compose_service_mismatch")
    return canonical({
        "schema": "seo-master-deployment/v1",
        "source_commit": commit,
        "images": images,
        "database": schema_heads(blob("shared/schema_state.py")),
        "configuration": {
            "compose_sha256": sha256(compose),
            "environment_template_sha256": sha256(blob(".env.example")),
        },
        "wordpress": {"archive_sha256": verified.archive_sha256,
                      "version": verified.plugin_version, "key_id": verified.key_id},
    })


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--revision", required=True)
    parser.add_argument("--package", type=Path, required=True)
    parser.add_argument("--trust-file", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--image", action="append", required=True, metavar="SERVICE=REGISTRY/PATH@sha256:DIGEST")
    args = parser.parse_args()
    try:
        with args.trust_file.open(encoding="utf-8") as stream:
            keys = trust_keys(stream.read(8193))
        data = assemble(args.revision, read_package_file(args.package), keys, args.image)
        with args.output.open("xb") as stream_out:
            stream_out.write(data)
    except (ValueError, KeyError, TypeError, SyntaxError, OSError, subprocess.SubprocessError, yaml.YAMLError):
        print("DEPLOYMENT_MANIFEST_REJECTED", file=sys.stderr)
        return 2
    print("Deployment manifest SHA-256", sha256(data))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
