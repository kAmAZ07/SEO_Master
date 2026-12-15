"""Check the config and every historical layer of one disposable Docker image."""

import gzip
import hashlib
import json
from pathlib import Path
import tarfile
from typing import Protocol


class Reader(Protocol):
    def read(self, size: int, /) -> bytes: ...


def _check_stream(stream: Reader, markers: tuple[bytes, ...]) -> None:
    overlap = max(map(len, markers)) - 1
    tail = b""
    while chunk := stream.read(1024 * 1024):
        data = tail + chunk
        if any(value in data for value in markers):
            raise AssertionError("fixture_credential_in_image")
        tail = data[-overlap:] if overlap else b""


def check_saved_image(path: Path, values: list[str]) -> tuple[int, str]:
    """Scan raw tar bytes, including names and deleted files. Never extract paths."""
    markers = tuple(value.encode() for value in values if value)
    if not markers:
        raise ValueError("fixture_credentials_required")
    with tarfile.open(path, "r:") as archive:
        info = archive.getmember("manifest.json")
        if not info.isfile() or info.size > 1024 * 1024:
            raise ValueError("image_manifest_invalid")
        manifest = archive.extractfile(info)
        if manifest is None:
            raise ValueError("image_manifest_invalid")
        with manifest:
            image, = json.load(manifest)
        layers = image["Layers"]
        if not isinstance(layers, list) or not layers:
            raise ValueError("image_layers_missing")
        config_hash = hashlib.sha256()
        for index, name in enumerate([image["Config"], *layers]):
            member = archive.getmember(name)
            if not member.isfile() or not member.size:
                raise ValueError("image_member_invalid")
            source = archive.extractfile(member)
            if source is None:
                raise ValueError("image_member_missing")
            with source:
                prefix = source.read(512)
                source.seek(0)
                if index == 0:
                    _check_stream(source, markers)
                    source.seek(0)
                    while chunk := source.read(1024 * 1024):
                        config_hash.update(chunk)
                elif prefix.startswith(b"\x1f\x8b"):
                    with gzip.GzipFile(fileobj=source, mode="rb") as decoded:
                        _check_stream(decoded, markers)
                elif len(prefix) == 512 and (prefix[257:262] == b"ustar" or not any(prefix)):
                    _check_stream(source, markers)
                else:
                    raise ValueError("unsupported_image_layer_encoding")
    return len(layers), "sha256:" + config_hash.hexdigest()
