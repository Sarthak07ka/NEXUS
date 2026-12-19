"""Hardened loopback-only HTTP server and JSON API for NEXUS."""

from __future__ import annotations

import hmac
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import html
import ipaddress
import json
from pathlib import Path
import re
import secrets
import socket
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from . import __version__
from .adapters import AdapterRegistry, build_default_registry
from .models import ExecutionPolicy, default_db_path
from .orchestrator import DispatchError, NexusOrchestrator
from .store import NexusStore, StaleAssignmentError, StaleContextError
from .workspace import WorkspaceInspectionError, build_isolation_plan, inspect_git_workspace

STATIC_DIR = Path(__file__).resolve().parent / "static"
ALLOWED_STATIC_FILES: dict[str, tuple[str, str]] = {
    "/static/styles.css": ("styles.css", "text/css; charset=utf-8"),
    "/static/app.js": ("app.js", "application/javascript; charset=utf-8"),
}

LOOPBACK_HOSTNAMES = frozenset({"127.0.0.1", "localhost", "::1"})
MAX_REQUEST_BODY_BYTES = 1_048_576  # 1 MiB
CSRF_HEADER_NAME = "X-NEXUS-CSRF"
CSRF_PLACEHOLDER = "__NEXUS_CSRF_TOKEN__"

CONV_ROUTE_RE = re.compile(r"^/api/conversations/([a-zA-Z0-9_-]+)$")
CONV_MESSAGES_RE = re.compile(r"^/api/conversations/([a-zA-Z0-9_-]+)/messages$")
CONV_ASSIGNMENT_PREVIEW_RE = re.compile(r"^/api/conversations/([a-zA-Z0-9_-]+)/assignment-preview$")
CONV_ASSIGNMENTS_RE = re.compile(r"^/api/conversations/([a-zA-Z0-9_-]+)/assignments$")
CONV_HANDOFF_RE = re.compile(r"^/api/conversations/([a-zA-Z0-9_-]+)/handoff$")
CONV_EVENTS_RE = re.compile(r"^/api/conversations/([a-zA-Z0-9_-]+)/events$")
CONV_CONTEXT_PREVIEW_RE = re.compile(r"^/api/conversations/([a-zA-Z0-9_-]+)/context-preview$")

CSP_HEADER = (
    "default-src 'self'; "
    "script-src 'self'; "
    "style-src 'self'; "
    "img-src 'self' data:; "
    "connect-src 'self'; "
    "frame-ancestors 'none'; "
    "base-uri 'none'; "
    "form-action 'self'"
)


def validate_loopback_host(host: str) -> str:
    """Validate that the requested bind host strictly refers to loopback."""
    clean = host.strip().lower()
    if clean == "localhost":
        return "127.0.0.1"
    try:
        addr = ipaddress.ip_address(clean)
    except ValueError as exc:
        raise ValueError(
            f"Refusing to bind non-loopback host '{host}'. NEXUS binds only to loopback "
            "(127.0.0.1, ::1, or localhost)."
        ) from exc
    if not addr.is_loopback:
        raise ValueError(
            f"Refusing to bind non-loopback IP '{host}'. NEXUS binds only to loopback "
            "(127.0.0.1 or ::1)."
        )
    return str(addr)


def _extract_host_without_port(raw_host: str) -> tuple[str | None, int | None]:
    raw = raw_host.strip().lower()
    if not raw:
        return None, None
    parsed = urlparse(f"http://{raw}")
    if parsed.path or parsed.query or parsed.fragment or parsed.username or parsed.password:
        return None, None
    return parsed.hostname, parsed.port


class NexusHTTPServer(ThreadingHTTPServer):
    """Loopback-only threaded HTTP server carrying NEXUS state and CSRF token."""

    allow_reuse_address = True
    daemon_threads = True

    def __init__(
        self,
        server_address: tuple[str, int],
        *,
        store: NexusStore,
        registry: AdapterRegistry,
        policy: ExecutionPolicy,
        csrf_token: str | None = None,
    ) -> None:
        host = validate_loopback_host(server_address[0])
        port = int(server_address[1])
        self.address_family = (
            socket.AF_INET6 if ipaddress.ip_address(host).version == 6 else socket.AF_INET
        )
        self.bind_host = host
        self.store = store
        self.registry = registry
        self.policy = policy
        self.orchestrator = NexusOrchestrator(store=store, registry=registry, policy=policy)
        self.csrf_token = csrf_token or secrets.token_urlsafe(32)
        super().__init__((host, port), NexusRequestHandler)
        self.bind_port = int(self.server_address[1])


class NexusRequestHandler(BaseHTTPRequestHandler):
    """Strict local API & static asset handler with CSRF, Host, and Origin checks."""

    server: NexusHTTPServer  # type: ignore[assignment]
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        # Keep stdout clean in tests and normal use; subclasses can override for verbose logging.
        return

    def _add_security_headers(self, *, cache_no_store: bool = True) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("Content-Security-Policy", CSP_HEADER)
        self.send_header("Cross-Origin-Resource-Policy", "same-origin")
        if cache_no_store:
            self.send_header("Cache-Control", "no-store")

    def _send_bytes(
        self,
        status: int,
        body: bytes,
        content_type: str,
        *,
        cache_no_store: bool = True,
    ) -> None:
        self.send_response(status)
        self._add_security_headers(cache_no_store=cache_no_store)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, status: int, payload: dict[str, Any]) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send_bytes(status, raw, "application/json; charset=utf-8", cache_no_store=True)

    def _send_error_json(self, status: int, code: str, message: str) -> None:
        self._send_json(status, {"error": {"code": code, "message": message}})

    def _validate_host_header(self) -> bool:
        raw_host = self.headers.get("Host")
        if not raw_host:
            self._send_error_json(HTTPStatus.FORBIDDEN, "invalid_host", "Missing Host header.")
            return False
        hostname, port = _extract_host_without_port(raw_host)
        if hostname not in LOOPBACK_HOSTNAMES:
            self._send_error_json(
                HTTPStatus.FORBIDDEN,
                "invalid_host",
                "Host header must target loopback (127.0.0.1, localhost, or [::1]).",
            )
            return False
        if port is not None and port != self.server.bind_port:
            self._send_error_json(
                HTTPStatus.FORBIDDEN,
                "invalid_host_port",
                "Host header port does not match this NEXUS server port.",
            )
            return False
        return True

    def _validate_state_changing_request(self) -> bool:
        # 1. Block cross-site browser requests via Sec-Fetch-Site when present.
        sec_fetch_site = self.headers.get("Sec-Fetch-Site")
        if sec_fetch_site and sec_fetch_site.strip().lower() not in ("same-origin", "none"):
            self._send_error_json(
                HTTPStatus.FORBIDDEN,
                "cross_site_blocked",
                "Cross-site state-changing requests are forbidden.",
            )
            return False

        # 2. Enforce same-origin Origin header when present.
        origin = self.headers.get("Origin")
        if origin:
            parsed = urlparse(origin.strip())
            if (
                parsed.scheme != "http"
                or (parsed.hostname or "").lower() not in LOOPBACK_HOSTNAMES
                or parsed.port != self.server.bind_port
            ):
                self._send_error_json(
                    HTTPStatus.FORBIDDEN,
                    "invalid_origin",
                    "Origin header does not match this local NEXUS instance.",
                )
                return False

        # 3. Require valid per-session CSRF token in custom header.
        provided = self.headers.get(CSRF_HEADER_NAME) or ""
        if not hmac.compare_digest(provided.encode("utf-8"), self.server.csrf_token.encode("utf-8")):
            self._send_error_json(
                HTTPStatus.FORBIDDEN,
                "invalid_csrf",
                f"Missing or invalid {CSRF_HEADER_NAME} token.",
            )
            return False

        return True

    def _read_json_body(self, *, required: bool = True) -> tuple[dict[str, Any] | None, bool]:
        raw_length = self.headers.get("Content-Length")
        if raw_length is None:
            if not required:
                return {}, True
            self._send_error_json(HTTPStatus.BAD_REQUEST, "missing_length", "Content-Length header is required.")
            return None, False
        try:
            length = int(raw_length)
        except ValueError:
            self._send_error_json(HTTPStatus.BAD_REQUEST, "invalid_length", "Invalid Content-Length header.")
            return None, False
        if length < 0:
            self._send_error_json(HTTPStatus.BAD_REQUEST, "invalid_length", "Negative Content-Length header.")
            return None, False
        if length > MAX_REQUEST_BODY_BYTES:
            self._send_error_json(
                HTTPStatus.REQUEST_ENTITY_TOO_LARGE,
                "payload_too_large",
                f"Request body exceeds {MAX_REQUEST_BODY_BYTES} bytes.",
            )
            return None, False

        if length == 0:
            if required:
                self._send_error_json(HTTPStatus.BAD_REQUEST, "empty_body", "JSON request body is required.")
                return None, False
            return {}, True

        content_type = (self.headers.get("Content-Type") or "").split(";", 1)[0].strip().lower()
        if content_type != "application/json":
            self._send_error_json(
                HTTPStatus.UNSUPPORTED_MEDIA_TYPE,
                "unsupported_media_type",
                "Content-Type must be application/json.",
            )
            return None, False

        raw = self.rfile.read(length)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._send_error_json(HTTPStatus.BAD_REQUEST, "invalid_json", "Request body must be valid UTF-8 JSON.")
            return None, False

        if not isinstance(data, dict):
            self._send_error_json(HTTPStatus.BAD_REQUEST, "invalid_json_type", "JSON body must be an object.")
            return None, False
        return data, True

    def _serve_index(self) -> None:
        index_path = STATIC_DIR / "index.html"
        content = index_path.read_text(encoding="utf-8")
        rendered = content.replace(CSRF_PLACEHOLDER, html.escape(self.server.csrf_token, quote=True))
        self._send_bytes(
            HTTPStatus.OK,
            rendered.encode("utf-8"),
            "text/html; charset=utf-8",
            cache_no_store=True,
        )

    def _serve_static(self, path: str) -> bool:
        entry = ALLOWED_STATIC_FILES.get(path)
        if not entry:
            return False
        filename, content_type = entry
        asset_path = STATIC_DIR / filename
        if not asset_path.is_file():
            self._send_error_json(HTTPStatus.NOT_FOUND, "not_found", "Static asset not found.")
            return True
        self._send_bytes(HTTPStatus.OK, asset_path.read_bytes(), content_type, cache_no_store=True)
        return True

    def do_GET(self) -> None:  # noqa: N802
        if not self._validate_host_header():
            return
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        query = parse_qs(parsed.query)

        if path == "/":
            self._serve_index()
            return
        if self._serve_static(path):
            return
        if path == "/api/status":
            providers = self.server.orchestrator.list_providers()
            local = next((p for p in providers if p["integration_kind"] == "apple_on_device"), None)
            readiness_counts: dict[str, int] = {}
            for p in providers:
                overall = (p.get("readiness") or {}).get("overall_status", "not_ready")
                readiness_counts[overall] = readiness_counts.get(overall, 0) + 1
            self._send_json(
                HTTPStatus.OK,
                {
                    "name": "NEXUS",
                    "version": __version__,
                    "bind_host": self.server.bind_host,
                    "bind_port": self.server.bind_port,
                    "loopback_only": True,
                    "live_execution_hard_disabled": True,
                    "external_execution_hard_disabled": True,
                    "apple_local_status": local["availability"] if local else "off",
                    "policy": self.server.policy.to_dict(),
                    "provider_count": len(providers),
                    "ready_provider_count": sum(1 for p in providers if (p.get("readiness") or {}).get("ready")),
                    "enabled_provider_count": sum(1 for p in providers if p["execution_enabled"]),
                    "readiness_counts": readiness_counts,
                    "db_path": str(self.server.store.db_path),
                },
            )
            return
        if path == "/api/providers":
            self._send_json(
                HTTPStatus.OK,
                {
                    "providers": self.server.orchestrator.list_providers(),
                    "policy": self.server.policy.to_dict(),
                },
            )
            return
        if path == "/api/conversations":
            self._send_json(HTTPStatus.OK, {"conversations": self.server.store.list_conversations()})
            return

        match = CONV_CONTEXT_PREVIEW_RE.match(path)
        if match:
            conv_id = match.group(1)
            try:
                snapshot = self.server.orchestrator.preview_context(conv_id)
            except DispatchError as exc:
                self._send_error_json(HTTPStatus.NOT_FOUND, "not_found", str(exc))
                return
            self._send_json(HTTPStatus.OK, {"context_preview": snapshot})
            return

        match = CONV_EVENTS_RE.match(path)
        if match:
            conv_id = match.group(1)
            if self.server.store.get_conversation(conv_id) is None:
                self._send_error_json(HTTPStatus.NOT_FOUND, "not_found", "Conversation not found.")
                return
            try:
                after_id = int(query.get("after_id", ["0"])[0])
                limit = int(query.get("limit", ["200"])[0])
            except ValueError:
                self._send_error_json(HTTPStatus.BAD_REQUEST, "invalid_query", "after_id and limit must be integers.")
                return
            events = self.server.store.list_events(conv_id, after_id=after_id, limit=limit)
            snapshot = self.server.store.get_conversation_snapshot(conv_id)
            assert snapshot is not None
            self._send_json(
                HTTPStatus.OK,
                {
                    "events": events,
                    "last_event_id": snapshot["last_event_id"],
                    "messages": snapshot["messages"],
                    "runs": snapshot["runs"],
                    "conversation": snapshot["conversation"],
                },
            )
            return

        match = CONV_ROUTE_RE.match(path)
        if match:
            conv_id = match.group(1)
            snapshot = self.server.store.get_conversation_snapshot(conv_id)
            if snapshot is None:
                self._send_error_json(HTTPStatus.NOT_FOUND, "not_found", "Conversation not found.")
                return
            self._send_json(HTTPStatus.OK, snapshot)
            return

        self._send_error_json(HTTPStatus.NOT_FOUND, "not_found", f"Route not found: {path}")

    def do_POST(self) -> None:  # noqa: N802
        if not self._validate_host_header():
            return
        if not self._validate_state_changing_request():
            return
        parsed = urlparse(self.path)
        path = unquote(parsed.path)
        query = parse_qs(parsed.query)

        if path == "/api/workspace/inspect-and-plan":
            data, ok = self._read_json_body(required=True)
            if not ok or data is None:
                return
            raw_path = data.get("path")
            raw_targets = data.get("targets")
            if raw_targets is not None and (
                not isinstance(raw_targets, list) or not all(isinstance(t, str) for t in raw_targets)
            ):
                self._send_error_json(HTTPStatus.BAD_REQUEST, "invalid_targets", "targets must be a list of strings.")
                return

            resolved_targets: list[str] = []
            display_names: dict[str, str] = {}
            unknown_targets: list[str] = []
            seen_targets: set[str] = set()
            source_targets = raw_targets if raw_targets is not None else self.server.registry.list_ids()
            for raw_t in source_targets:
                pid = self.server.registry.resolve_id(raw_t)
                if pid is None:
                    unknown_targets.append(raw_t)
                    continue
                if pid not in seen_targets:
                    seen_targets.add(pid)
                    resolved_targets.append(pid)
                    adapter = self.server.registry.get(pid)
                    display_names[pid] = adapter.display_name if adapter else pid
            if unknown_targets:
                self._send_error_json(
                    HTTPStatus.BAD_REQUEST,
                    "unknown_targets",
                    f"Unknown provider target(s): {', '.join(unknown_targets)}",
                )
                return

            try:
                inspection = inspect_git_workspace(raw_path)
            except WorkspaceInspectionError as exc:
                self._send_json(
                    exc.http_status,
                    {
                        "error": {
                            "code": exc.code,
                            "message": exc.message,
                        },
                        "details": exc.details,
                    },
                )
                return

            isolation_plan = build_isolation_plan(
                inspection,
                resolved_targets,
                display_names=display_names,
            )
            self._send_json(
                HTTPStatus.OK,
                {
                    "inspection": inspection,
                    "isolation_plan": isolation_plan,
                },
            )
            return

        if path == "/api/conversations":
            data, ok = self._read_json_body(required=False)
            if not ok or data is None:
                return
            title = data.get("title")
            if title is not None and not isinstance(title, str):
                self._send_error_json(HTTPStatus.BAD_REQUEST, "invalid_title", "title must be a string.")
                return
            conv = self.server.store.create_conversation(title=title)
            preview = self.server.orchestrator.preview_context(conv["id"])
            self._send_json(HTTPStatus.CREATED, {"conversation": conv, "context_preview": preview})
            return

        match = CONV_MESSAGES_RE.match(path)
        if match:
            conv_id = match.group(1)
            data, ok = self._read_json_body(required=True)
            if not ok or data is None:
                return
            prompt = data.get("prompt")
            targets = data.get("targets")
            expected_fp = data.get("expected_context_fingerprint")
            timeout_seconds = data.get("timeout_seconds")
            wait_flag = bool(data.get("wait", False)) or query.get("wait", ["false"])[0].lower() in ("1", "true")
            if not isinstance(prompt, str):
                self._send_error_json(HTTPStatus.BAD_REQUEST, "invalid_prompt", "prompt must be a string.")
                return
            if not isinstance(expected_fp, str) or not expected_fp.strip():
                self._send_error_json(
                    HTTPStatus.BAD_REQUEST,
                    "missing_context_fingerprint",
                    "expected_context_fingerprint is required; load context-preview before sending.",
                )
                return
            if targets is not None and (not isinstance(targets, list) or not all(isinstance(t, str) for t in targets)):
                self._send_error_json(HTTPStatus.BAD_REQUEST, "invalid_targets", "targets must be a list of strings.")
                return
            if timeout_seconds is not None and not isinstance(timeout_seconds, (int, float)):
                self._send_error_json(HTTPStatus.BAD_REQUEST, "invalid_timeout", "timeout_seconds must be numeric.")
                return
            try:
                outcome = self.server.orchestrator.dispatch_prompt(
                    conversation_id=conv_id,
                    prompt=prompt,
                    targets=targets,
                    expected_context_fingerprint=expected_fp,
                    timeout_seconds=timeout_seconds,
                    wait=wait_flag,
                )
            except StaleContextError as exc:
                self._send_json(
                    HTTPStatus.CONFLICT,
                    {
                        "error": {
                            "code": "stale_context_preview",
                            "message": str(exc),
                            "expected_context_fingerprint": exc.expected_fingerprint,
                            "current_context_fingerprint": exc.current_snapshot["context_fingerprint"],
                        },
                        "context_preview": exc.current_snapshot,
                    },
                )
                return
            except DispatchError as exc:
                status = HTTPStatus.NOT_FOUND if "not found" in str(exc).lower() else HTTPStatus.BAD_REQUEST
                self._send_error_json(status, "dispatch_error", str(exc))
                return
            self._send_json(HTTPStatus.OK if wait_flag else HTTPStatus.ACCEPTED, outcome)
            return

        match = CONV_ASSIGNMENT_PREVIEW_RE.match(path)
        if match:
            conv_id = match.group(1)
            data, ok = self._read_json_body(required=True)
            if not ok or data is None:
                return
            assignments = data.get("assignments")
            if not isinstance(assignments, dict):
                self._send_error_json(
                    HTTPStatus.BAD_REQUEST,
                    "invalid_assignments",
                    "assignments must be an object mapping provider_id to task text.",
                )
                return
            try:
                preview = self.server.orchestrator.preview_assignments(conv_id, assignments)
            except DispatchError as exc:
                status = HTTPStatus.NOT_FOUND if "not found" in str(exc).lower() else HTTPStatus.BAD_REQUEST
                self._send_error_json(status, "assignment_error", str(exc))
                return
            self._send_json(HTTPStatus.OK, {"assignment_preview": preview})
            return

        match = CONV_ASSIGNMENTS_RE.match(path)
        if match:
            conv_id = match.group(1)
            data, ok = self._read_json_body(required=True)
            if not ok or data is None:
                return
            assignments = data.get("assignments")
            expected_ctx_fp = data.get("expected_context_fingerprint")
            expected_asg_fp = data.get("expected_assignment_fingerprint")
            timeout_seconds = data.get("timeout_seconds")
            wait_flag = bool(data.get("wait", False)) or query.get("wait", ["false"])[0].lower() in ("1", "true")
            if not isinstance(assignments, dict):
                self._send_error_json(
                    HTTPStatus.BAD_REQUEST,
                    "invalid_assignments",
                    "assignments must be an object mapping provider_id to task text.",
                )
                return
            if not isinstance(expected_ctx_fp, str) or not expected_ctx_fp.strip():
                self._send_error_json(
                    HTTPStatus.BAD_REQUEST,
                    "missing_context_fingerprint",
                    "expected_context_fingerprint is required; preview assignments first.",
                )
                return
            if not isinstance(expected_asg_fp, str) or not expected_asg_fp.strip():
                self._send_error_json(
                    HTTPStatus.BAD_REQUEST,
                    "missing_assignment_fingerprint",
                    "expected_assignment_fingerprint is required; preview assignments first.",
                )
                return
            if timeout_seconds is not None and not isinstance(timeout_seconds, (int, float)):
                self._send_error_json(HTTPStatus.BAD_REQUEST, "invalid_timeout", "timeout_seconds must be numeric.")
                return
            try:
                outcome = self.server.orchestrator.dispatch_assignments(
                    conversation_id=conv_id,
                    assignments=assignments,
                    expected_context_fingerprint=expected_ctx_fp,
                    expected_assignment_fingerprint=expected_asg_fp,
                    timeout_seconds=timeout_seconds,
                    wait=wait_flag,
                )
            except StaleAssignmentError as exc:
                self._send_json(
                    HTTPStatus.CONFLICT,
                    {
                        "error": {
                            "code": "stale_assignment_preview",
                            "reason": exc.reason,
                            "message": str(exc),
                            "expected_context_fingerprint": exc.expected_context_fingerprint,
                            "expected_assignment_fingerprint": exc.expected_assignment_fingerprint,
                            "current_context_fingerprint": exc.current_preview["context_fingerprint"],
                            "current_assignment_fingerprint": exc.current_preview["assignment_fingerprint"],
                        },
                        "assignment_preview": exc.current_preview,
                    },
                )
                return
            except DispatchError as exc:
                status = HTTPStatus.NOT_FOUND if "not found" in str(exc).lower() else HTTPStatus.BAD_REQUEST
                self._send_error_json(status, "assignment_error", str(exc))
                return
            self._send_json(HTTPStatus.OK if wait_flag else HTTPStatus.ACCEPTED, outcome)
            return

        match = CONV_HANDOFF_RE.match(path)
        if match:
            conv_id = match.group(1)
            data, ok = self._read_json_body(required=True)
            if not ok or data is None:
                return
            source_message_id = data.get("source_message_id")
            targets = data.get("targets")
            instruction = data.get("instruction", "")
            timeout_seconds = data.get("timeout_seconds")
            wait_flag = bool(data.get("wait", False)) or query.get("wait", ["false"])[0].lower() in ("1", "true")
            if not isinstance(source_message_id, str) or not source_message_id.strip():
                self._send_error_json(
                    HTTPStatus.BAD_REQUEST,
                    "invalid_source_message_id",
                    "source_message_id must be a non-empty string.",
                )
                return
            if not isinstance(targets, list) or not all(isinstance(t, str) for t in targets):
                self._send_error_json(HTTPStatus.BAD_REQUEST, "invalid_targets", "targets must be a list of strings.")
                return
            if not isinstance(instruction, str):
                self._send_error_json(HTTPStatus.BAD_REQUEST, "invalid_instruction", "instruction must be a string.")
                return
            if timeout_seconds is not None and not isinstance(timeout_seconds, (int, float)):
                self._send_error_json(HTTPStatus.BAD_REQUEST, "invalid_timeout", "timeout_seconds must be numeric.")
                return
            try:
                outcome = self.server.orchestrator.dispatch_handoff(
                    conversation_id=conv_id,
                    source_message_id=source_message_id,
                    targets=targets,
                    instruction=instruction,
                    timeout_seconds=timeout_seconds,
                    wait=wait_flag,
                )
            except DispatchError as exc:
                status = HTTPStatus.NOT_FOUND if "not found" in str(exc).lower() else HTTPStatus.BAD_REQUEST
                self._send_error_json(status, "handoff_error", str(exc))
                return
            self._send_json(HTTPStatus.OK if wait_flag else HTTPStatus.ACCEPTED, outcome)
            return

        self._send_error_json(HTTPStatus.NOT_FOUND, "not_found", f"Route not found: {path}")

    def do_PATCH(self) -> None:  # noqa: N802
        if not self._validate_host_header():
            return
        if not self._validate_state_changing_request():
            return
        path = unquote(urlparse(self.path).path)
        match = CONV_ROUTE_RE.match(path)
        if not match:
            self._send_error_json(HTTPStatus.NOT_FOUND, "not_found", f"Route not found: {path}")
            return
        conv_id = match.group(1)
        data, ok = self._read_json_body(required=True)
        if not ok or data is None:
            return
        title = data.get("title")
        if not isinstance(title, str) or not title.strip():
            self._send_error_json(HTTPStatus.BAD_REQUEST, "invalid_title", "title must be a non-empty string.")
            return
        updated = self.server.store.rename_conversation(conv_id, title)
        if updated is None:
            self._send_error_json(HTTPStatus.NOT_FOUND, "not_found", "Conversation not found.")
            return
        self._send_json(HTTPStatus.OK, {"conversation": updated})

    def do_DELETE(self) -> None:  # noqa: N802
        if not self._validate_host_header():
            return
        if not self._validate_state_changing_request():
            return
        path = unquote(urlparse(self.path).path)
        match = CONV_ROUTE_RE.match(path)
        if not match:
            self._send_error_json(HTTPStatus.NOT_FOUND, "not_found", f"Route not found: {path}")
            return
        conv_id = match.group(1)
        deleted = self.server.store.delete_conversation(conv_id)
        if not deleted:
            self._send_error_json(HTTPStatus.NOT_FOUND, "not_found", "Conversation not found.")
            return
        self._send_json(HTTPStatus.OK, {"deleted": True, "conversation_id": conv_id})

    def do_PUT(self) -> None:  # noqa: N802
        if not self._validate_host_header():
            return
        if not self._validate_state_changing_request():
            return
        self._send_error_json(HTTPStatus.METHOD_NOT_ALLOWED, "method_not_allowed", "PUT is not supported.")


def create_server(
    *,
    host: str = "127.0.0.1",
    port: int = 8765,
    db_path: str | Path | None = None,
    registry: AdapterRegistry | None = None,
    policy: ExecutionPolicy | None = None,
    store: NexusStore | None = None,
    csrf_token: str | None = None,
) -> NexusHTTPServer:
    """Create a configured, loopback-only NEXUS HTTP server instance."""
    resolved_db_path = default_db_path() if db_path is None else Path(db_path)
    resolved_store = store or NexusStore(resolved_db_path)
    resolved_registry = registry or build_default_registry()
    resolved_policy = policy or ExecutionPolicy()
    return NexusHTTPServer(
        (host, port),
        store=resolved_store,
        registry=resolved_registry,
        policy=resolved_policy,
        csrf_token=csrf_token,
    )
