"""Use committed sources and an ephemeral signer. No registry or deployment."""

import json
import unittest

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from scripts.deployment_manifest import assemble, image_references, schema_heads
from scripts.image_checks import ImageService
from scripts.plugin_package import ROOT, committed_payload
from shared.plugin_package import build_package, public_key_bytes, sha256


class DeploymentManifestTests(unittest.TestCase):
    def setUp(self) -> None:
        self.images = [f"{s.value}=registry.example.test/seo/{s.value}@sha256:{sha256(s.value.encode())}"
                       for s in ImageService]

    def test_inventory_matches_signed_source_and_is_order_independent(self) -> None:
        commit, payload = committed_payload(ROOT, "HEAD")
        key = Ed25519PrivateKey.generate()
        public = public_key_bytes(key)
        trust = {sha256(public): public}
        package = build_package(payload, commit, key)
        result = assemble(commit, package, trust, self.images)
        self.assertEqual(result, assemble(commit, package, trust, self.images[::-1]))
        data = json.loads(result)
        self.assertEqual(data["source_commit"], commit)
        self.assertEqual(data["wordpress"]["archive_sha256"], sha256(package))
        self.assertEqual(len(data["images"]), 13)
        self.assertEqual(data["images"]["management-worker"], data["images"]["management-web"])
        self.assertEqual(set(data["database"]), {"CORE_HEAD", "MANAGEMENT_HEAD"})
        with self.assertRaises(ValueError):
            assemble(commit, package, {}, self.images)
        altered = {**payload, "readme.txt": payload["readme.txt"] + b"\nchanged\n"}
        for mismatch in (build_package(payload, "0" * 40, key), build_package(altered, commit, key)):
            with self.assertRaisesRegex(ValueError, "plugin_source_mismatch"):
                assemble(commit, mismatch, trust, self.images)

    def test_incomplete_or_mutable_image_input_fails(self) -> None:
        for entries in (self.images[:-1], self.images * 2, ["extra=" + self.images[0], *self.images],
                        [s.split("@")[0] + ":latest" for s in self.images],
                        [s.replace("registry.", "user:secret@registry.") for s in self.images]):
            with self.subTest(count=len(entries)), self.assertRaises(ValueError):
                image_references(entries)

    def test_missing_or_dynamic_revision_is_rejected(self) -> None:
        for source in (b"", b"CORE_HEAD = 'one'", b"CORE_HEAD = load()",
                       b"CORE_HEAD = 'a'\nCORE_HEAD = 'b'\nMANAGEMENT_HEAD = 'c'"):
            with self.assertRaises(ValueError):
                schema_heads(source)
