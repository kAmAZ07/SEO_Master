"""The sole supported mutating CMS transport: exact WordPress v2 command bytes."""
from datetime import datetime, timezone
import hashlib
import hmac
import json
import re
import secrets
import time
from typing import Any, NamedTuple

from shared.cms_http import CMSHttpClient
from shared.hitl_execution import BlockInspection, ExecutionError, WordPressBinding, canonical, digest, snapshot, validate_receipt
from shared.projects.scope import parse_scope


def decode(body: bytes) -> dict[str, Any]:
    def unique(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        value: dict[str, Any] = {}
        for key, item in pairs:
            if key in value:
                raise ExecutionError("cms_duplicate_json_key")
            value[key] = item
        return value
    try:
        value = json.loads(body, object_pairs_hook=unique, parse_constant=lambda _: (_ for _ in ()).throw(ValueError()))
    except (ValueError, UnicodeError):
        raise ExecutionError("cms_response_invalid") from None
    if not isinstance(value, dict):
        raise ExecutionError("cms_response_invalid")
    return value


def verify_signed(value: dict[str, Any], secret: str) -> None:
    signature = value.get("signature")
    key = hmac.new(secret.encode(), b"SEO-MASTER-RECEIPT-KEY-V2", hashlib.sha256).digest()
    unsigned = {name: item for name, item in value.items() if name != "signature"}
    expected = hmac.new(key, ("SEO-MASTER-RECEIPT-V2\n" + canonical(unsigned)).encode(), hashlib.sha256).hexdigest()
    if not isinstance(signature, str) or not hmac.compare_digest(signature, expected):
        raise ExecutionError("cms_signature_invalid")


class HeadingSnapshot(NamedTuple):
    heading: str
    post_content_sha256: str


class HeadingDryRun(NamedTuple):
    before: HeadingSnapshot
    after: HeadingSnapshot


class LinkDryRun(NamedTuple):
    post_content_sha256: str
    expected_post_content_sha256: str


class WordPressV2:
    def __init__(self, project_id: str, binding: WordPressBinding, secret: str, receipt_secret: str, *, http: CMSHttpClient | None = None):
        if (any(re.fullmatch(r"[0-9a-f]{64,128}", value) is None or len(set(value)) < 8 for value in (secret, receipt_secret))
                or hmac.compare_digest(secret, receipt_secret)):
            raise ExecutionError("cms_key_unconfigured")
        self.project_id, self.binding, self.secret = project_id, binding, secret
        self.receipt_secret = receipt_secret
        self.http = http or CMSHttpClient()
        parsed = parse_scope(binding.base_url)
        if parsed.origin.split(":", 1)[0] != "https" and not (http and http.policy.allow_private_hosts):
            raise ExecutionError("cms_https_required")

    async def call(self, route: str, payload: dict[str, Any] | None, *, operation_id: str = "-") -> dict[str, Any]:
        method, body = ("GET", b"") if payload is None else ("POST", canonical(payload).encode())
        stamp, nonce = str(int(time.time())), secrets.token_urlsafe(32)
        message = "\n".join(["SEO-MASTER-HMAC-V2", method, route, hashlib.sha256(body).hexdigest(), stamp,
                             nonce, self.binding.key_id, self.project_id, self.binding.site_id, operation_id])
        headers = {"Content-Type": "application/json", "X-SEO-Project-ID": self.project_id,
                   "X-SEO-Site-ID": self.binding.site_id, "X-SEO-Key-ID": self.binding.key_id,
                   "X-SEO-Timestamp": stamp, "X-SEO-Nonce": nonce, "X-SEO-Operation-ID": operation_id,
                   "X-SEO-Signature": hmac.new(self.secret.encode(), message.encode(), hashlib.sha256).hexdigest()}
        status, response = await self.http.request(method, self.binding.base_url.rstrip("/") + "/wp-json" + route, body, headers)
        if status == 404 and payload is None:
            raise ExecutionError("cms_operation_not_found")
        if status != 200:
            code = decode(response).get("code", "unknown")
            safe_code = code if isinstance(code, str) and re.fullmatch(r"[a-z_]{1,64}", code) else "unknown"
            raise ExecutionError(f"cms_request_rejected:{status}:{safe_code}")
        return decode(response)

    async def preflight(self, version: dict[str, Any], *, reverse_link: bool = False) -> dict[str, Any]:
        target = version["target"]
        entity = target.get("entity")
        if (not isinstance(entity, dict) or entity.get("kind") not in {"post", "page"}
                or not isinstance(entity.get("id"), str) or not entity["id"].isdigit()
                or not 1 <= int(entity["id"]) <= 2147483647
                or parse_scope(self.binding.base_url).origin != target["origin"]):
            raise ExecutionError("managed_cms_target_required")
        challenge = secrets.token_hex(32)
        answer = await self.call("/seo-master/v2/challenge", {"project_id": self.project_id, "site_id": self.binding.site_id, "challenge": challenge})
        verify_signed(answer, self.receipt_secret)
        if (answer.get("protocol") != "seo-master/v2" or answer.get("kind") != "challenge"
                or answer.get("challenge") != challenge or answer.get("site_id") != self.binding.site_id
                or answer.get("project_id") != self.project_id or answer.get("key_id") != self.binding.key_id
                or datetime.fromisoformat(answer["expires_at"].replace("Z", "+00:00")) <= datetime.now(timezone.utc)):
            raise ExecutionError("cms_pairing_invalid")
        # Public REST link binds the reviewed URL to the exact published entity.
        kind = "posts" if entity["kind"] == "post" else "pages"
        status, raw = await self.http.request("GET", self.binding.base_url.rstrip("/") + f"/wp-json/wp/v2/{kind}/{entity['id']}?_fields=id,link,status,type", b"", {})
        public = decode(raw)
        if (status != 200 or not isinstance(public.get("id"), int) or isinstance(public.get("id"), bool) or public["id"] != int(entity["id"])
                or public.get("link") != target["url"] or public.get("status") != "publish" or public.get("type") != entity["kind"]):
            raise ExecutionError("cms_target_url_mismatch")
        if version.get("execution_mode") == "managed" and version.get("operation_type") in {"h1", "internal_link"}:
            blocks = [p for p in version["preconditions"] if p["kind"] == "wordpress_block_v1"]
            if len(blocks) != 1 or blocks[0]["site_id"] != self.binding.site_id:
                raise ExecutionError("cms_precondition_conflict")
            field = version["operation_type"]
            if field == "h1":
                heading = await self.heading_snapshot(int(entity["id"]), target["url"])
                content_hash = heading.post_content_sha256
                state = {"state": "value", "value": heading.heading}
            else:
                value = version["changes"][0]["after"]
                link = json.loads(value)
                preview = await self.link_dry_run(int(entity["id"]), target["url"], blocks[0]["destination_id"],
                                                  link["target_url"], link["anchor"], reverse=reverse_link)
                content_hash = preview.post_content_sha256
                state = {"state": "value", "value": value} if reverse_link else {"state": "missing"}
            return snapshot({"entity_id": int(entity["id"]), "post_type": entity["kind"], "post_status": "publish",
                             "fields": {field: state}, "post_content_sha256": content_hash})
        result = await self.call("/seo-master/v2/snapshot", {"project_id": self.project_id,
                                 "site_id": self.binding.site_id, "entity_id": int(entity["id"])})
        before = snapshot(result.get("snapshot"))
        if result.get("digest") != digest(before):
            raise ExecutionError("cms_snapshot_digest_invalid")
        return before

    async def link_dry_run(self, entity_id: int, target_url: str, destination_id: int,
                           destination_url: str, anchor: str, *, reverse: bool = False) -> LinkDryRun:
        scope = parse_scope(self.binding.base_url)
        if (any(not isinstance(value, int) or isinstance(value, bool) or not 1 <= value <= 2147483647
                for value in (entity_id, destination_id))
                or entity_id == destination_id or target_url == destination_url
                or not scope.contains(target_url) or not scope.contains(destination_url)
                or not 3 <= len(anchor) <= 100 or anchor != anchor.strip()
                or re.search(r"[<>\x00-\x1f\x7f]", anchor)):
            raise ExecutionError("managed_cms_target_required")
        payload = {"project_id": self.project_id, "site_id": self.binding.site_id, "entity_id": entity_id,
                   "target_url": target_url, "destination_id": destination_id, "destination_url": destination_url,
                   "anchor": anchor, "challenge": secrets.token_hex(32)}
        if reverse:
            payload["reverse"] = True
        result = await self.call("/seo-master/v2/target-bound/link-dry-run", payload)
        expected = {**payload, "protocol": "seo-master/v2", "kind": "link_dry_run_v1", "key_id": self.binding.key_id}
        before, after = result.get("post_content_sha256"), result.get("expected_post_content_sha256")
        if (set(result) != {*expected, "signature", "post_content_sha256", "expected_post_content_sha256"}
                or any(type(result[key]) is not type(value) or result[key] != value for key, value in expected.items())
                or not isinstance(before, str) or not isinstance(after, str) or before == after
                or not re.fullmatch(r"[a-f0-9]{64}", before) or not re.fullmatch(r"[a-f0-9]{64}", after)):
            raise ExecutionError("cms_link_dry_run_invalid")
        verify_signed(result, self.receipt_secret)
        return LinkDryRun(before, after)

    async def inspect_block(self, payload: BlockInspection) -> dict[str, Any]:
        before = None
        if payload.field == "h1":
            view = await self.heading_snapshot(payload.entity_id, payload.target_url)
            preview = await self.heading_dry_run(payload.entity_id, payload.target_url, view, payload.text)
            before = view.heading
            start, end = view.post_content_sha256, preview.after.post_content_sha256
        else:
            if payload.destination_id is None or payload.destination_url is None:
                raise ExecutionError("invalid_block_target")
            start, end = await self.link_dry_run(payload.entity_id, payload.target_url,
                payload.destination_id, payload.destination_url, payload.text)
        return {"before": before, "site_id": self.binding.site_id, "post_content_sha256": start,
                "expected_post_content_sha256": end}

    async def heading_snapshot(self, entity_id: int, target_url: str) -> HeadingSnapshot:
        before, _ = await self._request_heading_view(entity_id, target_url)
        return before

    async def heading_dry_run(self, entity_id: int, target_url: str, before: HeadingSnapshot,
                              replacement: str) -> HeadingDryRun:
        observed, after_hash = await self._request_heading_view(entity_id, target_url, change={
            "before_sha256": before.post_content_sha256, "replacement": replacement,
        })
        if (observed != before or after_hash is None
                or (before.heading == replacement) != (before.post_content_sha256 == after_hash)):
            raise ExecutionError("cms_heading_dry_run_conflict")
        return HeadingDryRun(before=observed, after=HeadingSnapshot(replacement, after_hash))

    async def _request_heading_view(self, entity_id: int, target_url: str, *,
                                    change: dict[str, str] | None = None) -> tuple[HeadingSnapshot, str | None]:
        if (not isinstance(entity_id, int) or isinstance(entity_id, bool) or not 1 <= entity_id <= 2147483647
                or not parse_scope(self.binding.base_url).contains(target_url)):
            raise ExecutionError("managed_cms_target_required")
        payload = {"project_id": self.project_id, "site_id": self.binding.site_id, "entity_id": entity_id,
                   "target_url": target_url, "challenge": secrets.token_hex(32), **(change or {})}
        route = "heading-dry-run" if change is not None else "heading-snapshot"
        result = await self.call("/seo-master/v2/target-bound/" + route, payload)
        expected = {**payload, "protocol": "seo-master/v2", "kind": route.replace("-", "_") + "_v1",
                    "key_id": self.binding.key_id}
        heading, content_hash = result.get("heading"), result.get("post_content_sha256")
        response_keys = {*expected, "signature", "heading", "post_content_sha256"}
        after_hash = result.get("expected_post_content_sha256")
        if change is not None:
            response_keys.add("expected_post_content_sha256")
            if not isinstance(after_hash, str) or re.fullmatch(r"[a-f0-9]{64}", after_hash) is None:
                raise ExecutionError("cms_heading_snapshot_invalid")
        if (set(result) != response_keys
                or not isinstance(result["entity_id"], int) or isinstance(result["entity_id"], bool)
                or any(result[key] != value for key, value in expected.items())
                or not isinstance(heading, str) or not heading.strip()
                or re.search(r"[<>\x00-\x1f\x7f]", heading) is not None
                or not isinstance(content_hash, str) or re.fullmatch(r"[a-f0-9]{64}", content_hash) is None):
            raise ExecutionError("cms_heading_snapshot_invalid")
        try:
            if len(heading.encode("utf-8")) > 512:
                raise ExecutionError("cms_heading_snapshot_invalid")
            verify_signed(result, self.receipt_secret)
        except UnicodeError:
            raise ExecutionError("cms_heading_snapshot_invalid") from None
        return HeadingSnapshot(heading=heading, post_content_sha256=content_hash), after_hash

    async def dry_run(self, record: dict[str, Any]) -> None:
        rollback = record.get("operation_type") == "rollback"
        route = "/seo-master/v2/target-bound/rollback/dry-run" if rollback else "/seo-master/v2/target-bound/dry-run"
        result = await self.call(route, record["command"], operation_id=record["operation_id"])
        if (result.get("outcome") != "ready" or result.get("before") != record["before"] or result.get("after") != record["after"]
                or result.get("before_digest") != digest(record["before"]) or result.get("after_digest") != digest(record["after"])
                or result.get("proposal_hash") != record["command"]["proposal_hash"]):
            raise ExecutionError("cms_dry_run_conflict")
        if rollback and (result.get("operation_type") != "rollback" or result.get("original_operation_id") != record["original_operation_id"]
                         or result.get("original_receipt_id") != record["original_receipt_id"]):
            raise ExecutionError("cms_dry_run_conflict")

    async def apply(self, record: dict[str, Any]) -> dict[str, Any]:
        route = "/seo-master/v2/target-bound/rollback" if record.get("operation_type") == "rollback" else "/seo-master/v2/target-bound/apply"
        receipt = await self.call(route, record["command"], operation_id=record["operation_id"])
        return validate_receipt(receipt, record["command"], record["before"], record["after"], secret=self.receipt_secret, key_id=self.binding.key_id)

    async def status(self, record: dict[str, Any]) -> dict[str, Any]:
        receipt = await self.call("/seo-master/v2/operations/" + record["operation_id"], None, operation_id=record["operation_id"])
        return validate_receipt(receipt, record["command"], record["before"], record["after"], secret=self.receipt_secret, key_id=self.binding.key_id)
