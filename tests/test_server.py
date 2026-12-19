"""HTTP API, loopback-only enforcement, CSRF/Origin security, and end-to-end UI asset tests."""

from __future__ import annotations

import http.client
import json
import os
from pathlib import Path
import re
import stat
import tempfile
import threading
import time
import unittest
from unittest import mock

from nexus.adapters import AdapterRegistry, build_default_registry
from nexus.models import ExecutionPolicy
from nexus.server import CSRF_HEADER_NAME, create_server, validate_loopback_host
from nexus.testing.fake_adapters import TestOnlyFakeAdapter


class ServerSecurityAndIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "nexus.db"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def _start_server(self, *, registry=None, policy=None):
        server = create_server(
            host="127.0.0.1",
            port=0,
            db_path=self.db_path,
            registry=registry,
            policy=policy,
        )
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        return server, thread

    def _stop_server(self, server, thread) -> None:
        server.orchestrator.wait_for_idle(timeout=5.0)
        server.shutdown()
        server.server_close()
        server.store.close()
        thread.join(timeout=2.0)

    def _req(self, port: int, method: str, path: str, *, body=None, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            hdrs = dict(headers or {})
            payload = None
            if body is not None:
                if isinstance(body, (bytes, bytearray)):
                    payload = body
                elif isinstance(body, str):
                    payload = body.encode("utf-8")
                else:
                    payload = json.dumps(body).encode("utf-8")
                    hdrs.setdefault("Content-Type", "application/json")
            conn.request(method, path, body=payload, headers=hdrs)
            resp = conn.getresponse()
            raw = resp.read()
            return resp.status, dict(resp.getheaders()), raw
        finally:
            conn.close()

    def test_validate_loopback_host_rejects_non_loopback(self) -> None:
        self.assertEqual(validate_loopback_host("127.0.0.1"), "127.0.0.1")
        self.assertEqual(validate_loopback_host("localhost"), "127.0.0.1")
        self.assertEqual(validate_loopback_host("::1"), "::1")
        for bad in ("0.0.0.0", "::", "192.168.1.10", "10.0.0.1", "example.com"):
            with self.assertRaises(ValueError):
                validate_loopback_host(bad)

    def test_csrf_host_origin_payload_and_static_security_controls(self) -> None:
        server, thread = self._start_server(registry=build_default_registry(which=lambda _: None))
        try:
            port = server.bind_port

            # Fetch index page & extract CSRF token.
            status, hdrs, raw = self._req(port, "GET", "/")
            self.assertEqual(status, 200)
            self.assertEqual(hdrs.get("X-Content-Type-Options"), "nosniff")
            self.assertEqual(hdrs.get("X-Frame-Options"), "DENY")
            self.assertEqual(hdrs.get("Referrer-Policy"), "no-referrer")
            self.assertIn("default-src 'self'", hdrs.get("Content-Security-Policy", ""))
            self.assertEqual(hdrs.get("Cache-Control"), "no-store")
            html_text = raw.decode("utf-8")
            m = re.search(r'<meta name="nexus-csrf-token" content="([^"]+)">', html_text)
            self.assertIsNotNone(m)
            csrf = m.group(1)  # type: ignore[union-attr]
            self.assertEqual(csrf, server.csrf_token)

            # Static traversal blocked.
            status, _, _ = self._req(port, "GET", "/static/../server.py")
            self.assertEqual(status, 404)

            # Static assets served cleanly.
            for asset in ("/static/styles.css", "/static/app.js"):
                status, _, asset_raw = self._req(port, "GET", asset)
                self.assertEqual(status, 200)
                if asset == "/static/app.js":
                    js = asset_raw.decode("utf-8")
                    self.assertIn("contextPreviewOpen: true", js)
                    self.assertIn("if (!preservePreviewOpen || isDifferentConversation)", js)
                    self.assertIn("expected_context_fingerprint: expectedFp", js)
                    self.assertIn("expected_assignment_fingerprint: state.assignmentPreview.assignment_fingerprint", js)
                    self.assertIn("/assignment-preview", js)
                    self.assertIn("stale_assignment_preview", js)
                    self.assertIn('setAttribute("aria-expanded"', js)
                if asset == "/static/styles.css":
                    css = asset_raw.decode("utf-8")
                    self.assertIn(".context-preview-panel", css)
                    self.assertIn("overflow-y: auto", css)
                    self.assertIn("max-height: 180px", css)
            self.assertIn("Per-Agent Assignments", html_text)
            self.assertIn("may appear in later shared context", html_text)
            self.assertIn("PLANNING ONLY", html_text)
            self.assertIn("NOT a security, filesystem, or confidentiality sandbox", html_text)
            self.assertIn("unknown (not inspected)", html_text)
            self.assertIn("clean filters", html_text)
            self.assertNotIn("No file contents are read", html_text)

            # Spoofed Host header blocked.
            status, _, _ = self._req(port, "GET", "/api/status", headers={"Host": "evil.example:80"})
            self.assertEqual(status, 403)

            # Wrong port Host header blocked.
            status, _, _ = self._req(port, "GET", "/api/status", headers={"Host": f"127.0.0.1:{port + 1}"})
            self.assertEqual(status, 403)

            # Missing CSRF blocked on POST.
            status, _, _ = self._req(port, "POST", "/api/conversations", body={"title": "blocked"})
            self.assertEqual(status, 403)

            # Bad CSRF blocked on POST.
            status, _, _ = self._req(
                port,
                "POST",
                "/api/conversations",
                body={"title": "blocked"},
                headers={CSRF_HEADER_NAME: "wrong-token"},
            )
            self.assertEqual(status, 403)

            # Bad Origin blocked even with valid CSRF.
            status, _, _ = self._req(
                port,
                "POST",
                "/api/conversations",
                body={"title": "blocked"},
                headers={CSRF_HEADER_NAME: csrf, "Origin": "https://evil.example"},
            )
            self.assertEqual(status, 403)

            # Cross-site Sec-Fetch-Site blocked.
            status, _, _ = self._req(
                port,
                "POST",
                "/api/conversations",
                body={"title": "blocked"},
                headers={CSRF_HEADER_NAME: csrf, "Sec-Fetch-Site": "cross-site"},
            )
            self.assertEqual(status, 403)

            # Non-JSON Content-Type rejected.
            status, _, _ = self._req(
                port,
                "POST",
                "/api/conversations",
                body="not json",
                headers={CSRF_HEADER_NAME: csrf, "Content-Type": "text/plain"},
            )
            self.assertEqual(status, 415)

            # Malformed JSON rejected.
            status, _, _ = self._req(
                port,
                "POST",
                "/api/conversations",
                body="{bad",
                headers={CSRF_HEADER_NAME: csrf, "Content-Type": "application/json"},
            )
            self.assertEqual(status, 400)

            # Oversized body rejected (send declared Content-Length without streaming >1 MiB).
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                conn.putrequest("POST", "/api/conversations")
                conn.putheader(CSRF_HEADER_NAME, csrf)
                conn.putheader("Content-Type", "application/json")
                conn.putheader("Content-Length", str(1_048_576 + 10))
                conn.endheaders()
                resp = conn.getresponse()
                resp.read()
                status = resp.status
            finally:
                conn.close()
            self.assertEqual(status, 413)

            # Valid same-origin POST works and honest providers are returned.
            status, _, raw = self._req(port, "GET", "/api/providers")
            self.assertEqual(status, 200)
            providers = json.loads(raw.decode("utf-8"))["providers"]
            self.assertEqual(len(providers), 5)
            self.assertTrue(all(not p["execution_enabled"] for p in providers))
            self.assertTrue(all("safety_profile" in p and not p["safety_verified"] for p in providers))

            # Full dispatch against default real registry reports honest unavailable/unsupported statuses.
            same_origin = {CSRF_HEADER_NAME: csrf, "Origin": f"http://127.0.0.1:{port}"}
            status, _, raw = self._req(port, "POST", "/api/conversations", body={}, headers=same_origin)
            self.assertEqual(status, 201)
            created_data = json.loads(raw.decode("utf-8"))
            conv_id = created_data["conversation"]["id"]
            init_fp = created_data["context_preview"]["context_fingerprint"]

            # Missing expected_context_fingerprint is rejected (400).
            status, _, raw = self._req(
                port,
                "POST",
                f"/api/conversations/{conv_id}/messages",
                body={
                    "prompt": "Missing fingerprint",
                    "targets": ["antigravity"],
                    "wait": True,
                },
                headers=same_origin,
            )
            self.assertEqual(status, 400)
            self.assertEqual(json.loads(raw.decode("utf-8"))["error"]["code"], "missing_context_fingerprint")

            status, _, raw = self._req(
                port,
                "POST",
                f"/api/conversations/{conv_id}/messages",
                body={
                    "prompt": "Status check across all 5 real providers",
                    "targets": ["antigravity", "claude", "gemini", "codex", "chatgpt"],
                    "expected_context_fingerprint": init_fp,
                    "wait": True,
                },
                headers=same_origin,
            )
            self.assertEqual(status, 200)
            dispatch = json.loads(raw.decode("utf-8"))
            self.assertEqual(dispatch["run"]["status"], "failed")
            statuses = {r["provider_id"]: r["status"] for r in dispatch["results"]}
            self.assertEqual(
                statuses,
                {
                    "antigravity": "unavailable",
                    "claude": "unavailable",
                    "gemini": "unavailable",
                    "codex": "unavailable",
                    "chatgpt": "unsupported",
                },
            )
            # Verify assignment-preview and assignments endpoints enforce CSRF & safety checks on default registry.
            status, _, _ = self._req(
                port,
                "POST",
                f"/api/conversations/{conv_id}/assignment-preview",
                body={"assignments": {"antigravity": "T1"}},
            )
            self.assertEqual(status, 403)

            status, _, raw = self._req(
                port,
                "POST",
                f"/api/conversations/{conv_id}/assignment-preview",
                body={"assignments": {"antigravity": "T1", "chatgpt": "T2"}},
                headers=same_origin,
            )
            self.assertEqual(status, 200)
            asg_preview = json.loads(raw.decode("utf-8"))["assignment_preview"]
            status, _, raw = self._req(
                port,
                "POST",
                f"/api/conversations/{conv_id}/assignments",
                body={
                    "assignments": {"antigravity": "T1", "chatgpt": "T2"},
                    "expected_context_fingerprint": asg_preview["context_fingerprint"],
                    "expected_assignment_fingerprint": asg_preview["assignment_fingerprint"],
                    "wait": True,
                },
                headers=same_origin,
            )
            self.assertEqual(status, 200)
            asg_out = json.loads(raw.decode("utf-8"))
            self.assertEqual(asg_out["run"]["kind"], "assignments")
            asg_statuses = {r["provider_id"]: r["status"] for r in asg_out["results"]}
            self.assertEqual(asg_statuses, {"antigravity": "unavailable", "chatgpt": "unsupported"})

            # Missing/empty assignments rejected with 400.
            status, _, _ = self._req(
                port,
                "POST",
                f"/api/conversations/{conv_id}/assignment-preview",
                body={"assignments": {"antigravity": "   "}},
                headers=same_origin,
            )
            self.assertEqual(status, 400)

            # Workspace inspect-and-plan endpoint requires CSRF, blocks bad Origin, keeps providers disabled,
            # and performs read-only planning on a temporary repo without mutating conversations.
            status, _, _ = self._req(
                port,
                "POST",
                "/api/workspace/inspect-and-plan",
                body={"path": str(self._tmp.name)},
            )
            self.assertEqual(status, 403)

            status, _, _ = self._req(
                port,
                "POST",
                "/api/workspace/inspect-and-plan",
                body={"path": str(self._tmp.name)},
                headers={CSRF_HEADER_NAME: csrf, "Origin": "https://evil.example"},
            )
            self.assertEqual(status, 403)

            temp_repo = Path(self._tmp.name) / "ws-repo"
            temp_repo.mkdir()
            import subprocess as _sp
            _sp.run(["git", "-C", str(temp_repo), "init", "-b", "main"], check=True, capture_output=True)

            # Regression: GET /api/workspace/inspect-and-plan must NOT exist (even with JSON body and CSRF).
            status, _, _ = self._req(
                port,
                "GET",
                "/api/workspace/inspect-and-plan",
                body={"path": str(temp_repo), "targets": ["antigravity"]},
                headers=same_origin,
            )
            self.assertEqual(status, 404)

            # Also rejected without CSRF.
            status, _, _ = self._req(
                port,
                "GET",
                "/api/workspace/inspect-and-plan",
                body={"path": str(temp_repo)},
            )
            self.assertEqual(status, 404)

            msgs_before_ws = len(server.store.list_messages(conv_id))
            runs_before_ws = len(server.store.list_runs(conv_id))
            status, _, raw = self._req(
                port,
                "POST",
                "/api/workspace/inspect-and-plan",
                body={"path": str(temp_repo), "targets": ["antigravity", "claude", "gemini"]},
                headers=same_origin,
            )
            self.assertEqual(status, 200)
            ws_data = json.loads(raw.decode("utf-8"))
            self.assertEqual(Path(ws_data["inspection"]["repo_root"]), temp_repo.resolve())
            self.assertTrue(ws_data["inspection"]["head_unborn"])
            self.assertEqual(ws_data["inspection"]["status"]["working_tree_state"], "unknown_not_inspected")
            self.assertIsNone(ws_data["inspection"]["status"]["clean"])
            self.assertFalse(ws_data["inspection"]["git_status_invoked"])
            self.assertEqual(ws_data["isolation_plan"]["mode"], "planning_only")
            self.assertFalse(ws_data["isolation_plan"]["executed"])
            self.assertFalse(ws_data["isolation_plan"]["creates_git_writes"])
            self.assertFalse(ws_data["isolation_plan"]["sent_to_providers"])
            self.assertFalse(ws_data["isolation_plan"]["worktrees_are_security_sandbox"])
            self.assertFalse(ws_data["isolation_plan"]["plan_ready_for_future_review"])
            self.assertEqual(ws_data["isolation_plan"]["agent_count"], 3)
            self.assertEqual(len(server.store.list_messages(conv_id)), msgs_before_ws)
            self.assertEqual(len(server.store.list_runs(conv_id)), runs_before_ws)
            # Every real provider remains disabled.
            status, _, raw = self._req(port, "GET", "/api/providers")
            self.assertTrue(all(not p["execution_enabled"] for p in json.loads(raw.decode("utf-8"))["providers"]))
        finally:
            self._stop_server(server, thread)

    def test_end_to_end_concurrent_dispatch_and_handoff_via_http(self) -> None:
        registry = AdapterRegistry(
            [
                TestOnlyFakeAdapter("antigravity", "Antigravity [TEST-ONLY]", delay_seconds=0.05),
                TestOnlyFakeAdapter("claude", "Claude [TEST-ONLY]", delay_seconds=0.05),
                TestOnlyFakeAdapter("gemini", "Gemini [TEST-ONLY]", delay_seconds=0.05),
                TestOnlyFakeAdapter("codex", "Codex [TEST-ONLY]", mode="error"),
                TestOnlyFakeAdapter("chatgpt", "ChatGPT [TEST-ONLY]", delay_seconds=0.05),
            ]
        )
        server, thread = self._start_server(
            registry=registry,
            policy=ExecutionPolicy(allow_test_adapters=True),
        )
        try:
            port = server.bind_port
            headers = {
                CSRF_HEADER_NAME: server.csrf_token,
                "Origin": f"http://127.0.0.1:{port}",
            }

            # Create conversation (returns initial empty context preview + fingerprint).
            status, _, raw = self._req(port, "POST", "/api/conversations", body={}, headers=headers)
            self.assertEqual(status, 201)
            created_payload = json.loads(raw.decode("utf-8"))
            conv_id = created_payload["conversation"]["id"]
            init_fp = created_payload["context_preview"]["context_fingerprint"]

            # Dispatch asynchronously to all 5 providers concurrently (202 Accepted).
            xss_prompt = "<script>alert('xss')</script> Compare all five"
            status, _, raw = self._req(
                port,
                "POST",
                f"/api/conversations/{conv_id}/messages",
                body={
                    "prompt": xss_prompt,
                    "targets": ["antigravity", "claude", "gemini", "codex", "chatgpt"],
                    "expected_context_fingerprint": init_fp,
                },
                headers=headers,
            )
            self.assertEqual(status, 202)
            run_id = json.loads(raw.decode("utf-8"))["run"]["id"]

            # Poll events until run finishes.
            deadline = time.monotonic() + 3.0
            snapshot = None
            while time.monotonic() < deadline:
                status, _, raw = self._req(port, "GET", f"/api/conversations/{conv_id}/events?after_id=0")
                self.assertEqual(status, 200)
                snapshot = json.loads(raw.decode("utf-8"))
                run = next(r for r in snapshot["runs"] if r["id"] == run_id)
                if run["status"] != "running":
                    break
                time.sleep(0.05)

            assert snapshot is not None
            run = next(r for r in snapshot["runs"] if r["id"] == run_id)
            self.assertEqual(run["status"], "partial")
            self.assertEqual(len(run["results"]), 5)
            # Prompt preserved verbatim as JSON data (frontend uses textContent only).
            self.assertEqual(snapshot["messages"][0]["content"], xss_prompt)

            # Perform targeted handoff from Antigravity's response to 3 providers (sync wait=True).
            agy_msg_id = next(r["response_message_id"] for r in run["results"] if r["provider_id"] == "antigravity")
            status, _, raw = self._req(
                port,
                "POST",
                f"/api/conversations/{conv_id}/handoff",
                body={
                    "source_message_id": agy_msg_id,
                    "targets": ["claude", "gemini", "chatgpt"],
                    "instruction": "Review Antigravity's draft.",
                    "wait": True,
                },
                headers=headers,
            )
            self.assertEqual(status, 200)
            handoff_data = json.loads(raw.decode("utf-8"))
            self.assertEqual(handoff_data["run"]["status"], "completed")
            self.assertEqual(handoff_data["provenance"]["source_message_id"], agy_msg_id)
            self.assertEqual(handoff_data["targets"], ["claude", "gemini", "chatgpt"])

            # Verify context-preview endpoint discloses exact completed history and excludes Codex error.
            status, _, raw = self._req(port, "GET", f"/api/conversations/{conv_id}/context-preview")
            self.assertEqual(status, 200)
            preview = json.loads(raw.decode("utf-8"))["context_preview"]
            self.assertEqual(preview["excluded_by_status"].get("error"), 1)
            included_senders = [m["sender_id"] for m in preview["included_messages"]]
            self.assertNotIn("codex", included_senders)
            self.assertIn("antigravity", included_senders)
            self.assertIn("claude", included_senders)
            self.assertIn(xss_prompt, preview["transmitted_context_text"])

            # Race test: stale fingerprint (from empty conversation) returns 409 with zero writes/calls.
            calls_before_stale = len(registry.get("antigravity").calls)  # type: ignore[union-attr]
            msgs_before_stale = len(server.store.list_messages(conv_id))
            runs_before_stale = len(server.store.list_runs(conv_id))
            status, _, raw = self._req(
                port,
                "POST",
                f"/api/conversations/{conv_id}/messages",
                body={
                    "prompt": "Should be rejected as stale",
                    "targets": ["antigravity"],
                    "expected_context_fingerprint": init_fp,
                    "wait": True,
                },
                headers=headers,
            )
            self.assertEqual(status, 409)
            stale_payload = json.loads(raw.decode("utf-8"))
            self.assertEqual(stale_payload["error"]["code"], "stale_context_preview")
            self.assertEqual(
                stale_payload["context_preview"]["context_fingerprint"],
                preview["context_fingerprint"],
            )
            self.assertEqual(len(registry.get("antigravity").calls), calls_before_stale)  # type: ignore[union-attr]
            self.assertEqual(len(server.store.list_messages(conv_id)), msgs_before_stale)
            self.assertEqual(len(server.store.list_runs(conv_id)), runs_before_stale)

            # Resending with exact preview fingerprint succeeds and sends exact transmitted_context_text.
            status, _, raw = self._req(
                port,
                "POST",
                f"/api/conversations/{conv_id}/messages",
                body={
                    "prompt": "Deliberate resend",
                    "targets": ["antigravity"],
                    "expected_context_fingerprint": preview["context_fingerprint"],
                    "wait": True,
                },
                headers=headers,
            )
            self.assertEqual(status, 200)
            sent_prompt = registry.get("antigravity").calls[-1].prompt  # type: ignore[union-attr]
            self.assertEqual(
                sent_prompt,
                f"{preview['transmitted_context_text']}\n\n[CURRENT USER PROMPT]\nDeliberate resend",
            )

            # End-to-end per-agent assignments in the SAME conversation with stale race + no cross-leak.
            asg_tasks = {
                "antigravity": "HTTP_AGY_SECRET_TASK",
                "gemini": "HTTP_GEM_SECRET_TASK",
                "claude": "HTTP_CLA_SECRET_TASK",
            }
            status, _, raw = self._req(
                port,
                "POST",
                f"/api/conversations/{conv_id}/assignment-preview",
                body={"assignments": asg_tasks},
                headers=headers,
            )
            self.assertEqual(status, 200)
            asg_prev = json.loads(raw.decode("utf-8"))["assignment_preview"]

            # Missing assignment fingerprint rejected (400).
            status, _, raw = self._req(
                port,
                "POST",
                f"/api/conversations/{conv_id}/assignments",
                body={
                    "assignments": asg_tasks,
                    "expected_context_fingerprint": asg_prev["context_fingerprint"],
                },
                headers=headers,
            )
            self.assertEqual(status, 400)
            self.assertEqual(json.loads(raw.decode("utf-8"))["error"]["code"], "missing_assignment_fingerprint")

            # Tampered assignment text with old fingerprint rejected (409 stale_assignment_preview).
            agy_calls_before = len(registry.get("antigravity").calls)  # type: ignore[union-attr]
            status, _, raw = self._req(
                port,
                "POST",
                f"/api/conversations/{conv_id}/assignments",
                body={
                    "assignments": {**asg_tasks, "antigravity": "TAMPERED_TASK"},
                    "expected_context_fingerprint": asg_prev["context_fingerprint"],
                    "expected_assignment_fingerprint": asg_prev["assignment_fingerprint"],
                    "wait": True,
                },
                headers=headers,
            )
            self.assertEqual(status, 409)
            stale_asg = json.loads(raw.decode("utf-8"))
            self.assertEqual(stale_asg["error"]["code"], "stale_assignment_preview")
            self.assertEqual(len(registry.get("antigravity").calls), agy_calls_before)  # type: ignore[union-attr]

            # Valid assignment dispatch succeeds concurrently with zero cross-leak.
            status, _, raw = self._req(
                port,
                "POST",
                f"/api/conversations/{conv_id}/assignments",
                body={
                    "assignments": asg_tasks,
                    "expected_context_fingerprint": asg_prev["context_fingerprint"],
                    "expected_assignment_fingerprint": asg_prev["assignment_fingerprint"],
                    "wait": True,
                },
                headers=headers,
            )
            self.assertEqual(status, 200)
            asg_result = json.loads(raw.decode("utf-8"))
            self.assertEqual(asg_result["run"]["status"], "completed")
            self.assertIn("HTTP_AGY_SECRET_TASK", registry.get("antigravity").calls[-1].prompt)  # type: ignore[union-attr]
            self.assertNotIn("HTTP_GEM_SECRET_TASK", registry.get("antigravity").calls[-1].prompt)  # type: ignore[union-attr]
            self.assertNotIn("HTTP_CLA_SECRET_TASK", registry.get("antigravity").calls[-1].prompt)  # type: ignore[union-attr]
            self.assertIn("HTTP_GEM_SECRET_TASK", registry.get("gemini").calls[-1].prompt)  # type: ignore[union-attr]
            self.assertNotIn("HTTP_AGY_SECRET_TASK", registry.get("gemini").calls[-1].prompt)  # type: ignore[union-attr]

            # Rename and delete conversation.
            status, _, raw = self._req(
                port,
                "PATCH",
                f"/api/conversations/{conv_id}",
                body={"title": "Renamed E2E"},
                headers=headers,
            )
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(raw.decode("utf-8"))["conversation"]["title"], "Renamed E2E")

            status, _, raw = self._req(port, "DELETE", f"/api/conversations/{conv_id}", headers=headers)
            self.assertEqual(status, 200)
            self.assertTrue(json.loads(raw.decode("utf-8"))["deleted"])
        finally:
            self._stop_server(server, thread)

    def test_api_dispatch_refuses_sentinel_clis_on_temp_path_and_exposes_readiness(self) -> None:
        root = Path(self._tmp.name)
        marker = root / "api_sentinel.log"
        bin_dir = root / "sentinel-bin"
        bin_dir.mkdir(parents=True, exist_ok=True)
        for name in ("agy", "claude", "gemini", "codex"):
            script = bin_dir / name
            script.write_text(f'#!/bin/sh\necho "{name}" >> "{marker}"\nexit 0\n', encoding="utf-8")
            script.chmod(script.stat().st_mode | stat.S_IXUSR)

        with mock.patch.dict(os.environ, {"PATH": f"{bin_dir}:{os.environ.get('PATH', '')}"}):
            server, thread = self._start_server(registry=build_default_registry())
            try:
                port = server.bind_port
                headers = {
                    CSRF_HEADER_NAME: server.csrf_token,
                    "Origin": f"http://127.0.0.1:{port}",
                }

                # /api/status exposes hard-disabled flag and zero ready providers.
                status, _, raw = self._req(port, "GET", "/api/status")
                self.assertEqual(status, 200)
                st = json.loads(raw.decode("utf-8"))
                self.assertTrue(st["live_execution_hard_disabled"])
                self.assertEqual(st["ready_provider_count"], 0)
                self.assertEqual(st["enabled_provider_count"], 0)

                # /api/providers exposes honest 5-check readiness breakdown even when sentinel CLIs exist.
                status, _, raw = self._req(port, "GET", "/api/providers")
                self.assertEqual(status, 200)
                providers = {p["id"]: p for p in json.loads(raw.decode("utf-8"))["providers"]}
                for pid in ("antigravity", "claude", "gemini", "codex"):
                    self.assertEqual(providers[pid]["availability"], "available")
                    self.assertEqual(providers[pid]["readiness"]["overall_status"], "not_ready")
                    self.assertFalse(providers[pid]["readiness"]["ready"])
                    self.assertEqual(providers[pid]["block_code"], "live_execution_hard_disabled")
                self.assertEqual(providers["chatgpt"]["readiness"]["overall_status"], "unsupported")
                self.assertFalse(providers["chatgpt"]["readiness"]["ready"])

                # Shared prompt dispatch refuses all 4 present sentinel CLIs + ChatGPT without spawning.
                status, _, raw = self._req(port, "POST", "/api/conversations", body={}, headers=headers)
                created = json.loads(raw.decode("utf-8"))
                conv_id = created["conversation"]["id"]
                fp = created["context_preview"]["context_fingerprint"]

                status, _, raw = self._req(
                    port,
                    "POST",
                    f"/api/conversations/{conv_id}/messages",
                    body={
                        "prompt": "Attempt live dispatch",
                        "targets": ["antigravity", "claude", "gemini", "codex", "chatgpt"],
                        "expected_context_fingerprint": fp,
                        "wait": True,
                    },
                    headers=headers,
                )
                self.assertEqual(status, 200)
                out = json.loads(raw.decode("utf-8"))
                statuses = {r["provider_id"]: (r["status"], r["error_code"]) for r in out["results"]}
                for pid in ("antigravity", "claude", "gemini", "codex"):
                    self.assertEqual(statuses[pid], ("disabled_policy", "live_execution_hard_disabled"))
                self.assertEqual(statuses["chatgpt"], ("unsupported", "integration_unsupported"))

                # Assignment dispatch also refuses all present sentinel CLIs without spawning.
                tasks = {
                    "antigravity": "T1",
                    "claude": "T2",
                    "gemini": "T3",
                    "codex": "T4",
                }
                status, _, raw = self._req(
                    port,
                    "POST",
                    f"/api/conversations/{conv_id}/assignment-preview",
                    body={"assignments": tasks},
                    headers=headers,
                )
                prev = json.loads(raw.decode("utf-8"))["assignment_preview"]
                status, _, raw = self._req(
                    port,
                    "POST",
                    f"/api/conversations/{conv_id}/assignments",
                    body={
                        "assignments": tasks,
                        "expected_context_fingerprint": prev["context_fingerprint"],
                        "expected_assignment_fingerprint": prev["assignment_fingerprint"],
                        "wait": True,
                    },
                    headers=headers,
                )
                self.assertEqual(status, 200)
                asg_out = json.loads(raw.decode("utf-8"))
                for r in asg_out["results"]:
                    self.assertEqual(r["status"], "disabled_policy")
                    self.assertEqual(r["error_code"], "live_execution_hard_disabled")

                self.assertFalse(marker.exists(), "No benign sentinel executable may ever run!")
            finally:
                self._stop_server(server, thread)


if __name__ == "__main__":
    unittest.main()
