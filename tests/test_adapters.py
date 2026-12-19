"""Unit tests for provider adapter interface, honest detection, and CLI parsing."""

from __future__ import annotations

import json
import subprocess
import unittest

from nexus.adapters import (
    AdapterRegistry,
    AntigravityAdapter,
    ChatGPTUnsupportedAdapter,
    ClaudeAdapter,
    CodexAdapter,
    GeminiAdapter,
    build_default_registry,
)
from nexus.models import (
    AVAILABILITY_AVAILABLE,
    AVAILABILITY_MISSING_CLI,
    AVAILABILITY_UNSUPPORTED,
    COST_UNKNOWN,
    ProviderRequest,
    STATUS_COMPLETED,
    STATUS_ERROR,
    STATUS_TIMEOUT,
    STATUS_UNAVAILABLE,
    STATUS_UNSUPPORTED,
)
from nexus.testing.fake_adapters import TestOnlyFakeAdapter


def _fake_req(prompt: str = "hello world") -> ProviderRequest:
    return ProviderRequest(
        request_id="req_test",
        conversation_id="conv_test",
        run_id="run_test",
        prompt=prompt,
        timeout_seconds=5.0,
    )


class AdapterTests(unittest.TestCase):
    def test_default_registry_contains_five_honest_providers(self) -> None:
        registry = build_default_registry(which=lambda _name: None)
        infos = registry.probe_all()
        ids = [i.id for i in infos]
        self.assertEqual(ids, ["antigravity", "claude", "gemini", "codex", "chatgpt"])
        for info in infos:
            self.assertFalse(info.auth_verified)
            self.assertEqual(info.cost_policy, COST_UNKNOWN)
            self.assertFalse(info.is_test_only)
            if info.id == "chatgpt":
                self.assertEqual(info.availability, AVAILABILITY_UNSUPPORTED)
                self.assertFalse(info.supports_headless)
            else:
                self.assertEqual(info.availability, AVAILABILITY_MISSING_CLI)
                self.assertTrue(info.supports_headless)

    def test_registry_extensibility_and_aliases(self) -> None:
        registry = build_default_registry(which=lambda _name: None)
        custom = TestOnlyFakeAdapter("custom-local", "Custom Local [TEST-ONLY]", aliases=("cl",))
        registry.register(custom)
        self.assertEqual(len(registry.list_ids()), 6)
        self.assertEqual(registry.resolve_id("AGY"), "antigravity")
        self.assertEqual(registry.resolve_id("cl"), "custom-local")
        with self.assertRaises(ValueError):
            registry.register(TestOnlyFakeAdapter("custom-local"))

    def test_available_binary_still_does_not_claim_verified_auth_or_zero_cost(self) -> None:
        adapter = AntigravityAdapter(which=lambda name: f"/opt/bin/{name}")
        info = adapter.probe()
        self.assertEqual(info.availability, AVAILABILITY_AVAILABLE)
        self.assertEqual(info.binary_path, "/opt/bin/agy")
        self.assertFalse(info.auth_verified)
        self.assertEqual(info.cost_policy, COST_UNKNOWN)
        self.assertIn("not verified", info.cost_note.lower())

    def test_antigravity_cli_invocation_and_json_parse(self) -> None:
        captured: dict[str, object] = {}

        def fake_runner(argv, **kwargs):
            captured["argv"] = argv
            captured["kwargs"] = kwargs
            return subprocess.CompletedProcess(
                argv,
                0,
                stdout=json.dumps({"response": "Rebase replays commits.", "model": "gemini-test"}),
                stderr="",
            )

        adapter = AntigravityAdapter(which=lambda name: f"/mock/bin/{name}", runner=fake_runner)
        resp = adapter.invoke(_fake_req("What is git rebase?; rm -rf /"))
        self.assertEqual(resp.status, STATUS_COMPLETED)
        self.assertEqual(resp.content, "Rebase replays commits.")
        self.assertEqual(resp.model, "gemini-test")
        self.assertEqual(
            captured["argv"],
            ["/mock/bin/agy", "--sandbox", "-p", "What is git rebase?; rm -rf /", "--output-format", "json"],
        )
        self.assertNotIn("--dangerously-skip-permissions", captured["argv"])  # type: ignore[arg-type]
        self.assertFalse(captured["kwargs"]["shell"])  # type: ignore[index]
        info = adapter.probe()
        self.assertEqual(info.safety_profile, "no_documented_no_tool_mode")
        self.assertFalse(info.safety_verified)

    def test_claude_cli_json_and_error_flag(self) -> None:
        def ok_runner(argv, **kwargs):
            self.assertIn("--permission-mode", argv)
            self.assertIn("dontAsk", argv)
            self.assertIn("--disallowedTools", argv)
            self.assertNotIn("bypassPermissions", argv)
            self.assertNotIn("--dangerously-skip-permissions", argv)
            self.assertFalse(kwargs["shell"])
            return subprocess.CompletedProcess(
                argv,
                0,
                stdout=json.dumps({"type": "result", "result": "Claude answer", "is_error": False, "session_id": "s1"}),
                stderr="",
            )

        adapter = ClaudeAdapter(which=lambda _: "/mock/claude", runner=ok_runner)
        self.assertEqual(adapter.probe().safety_profile, "least_privilege_unverified")
        self.assertFalse(adapter.probe().safety_verified)
        resp = adapter.invoke(_fake_req())
        self.assertEqual(resp.status, STATUS_COMPLETED)
        self.assertEqual(resp.content, "Claude answer")
        self.assertEqual(resp.raw_metadata["session_id"], "s1")

        def err_runner(argv, **kwargs):
            return subprocess.CompletedProcess(
                argv,
                0,
                stdout=json.dumps({"type": "result", "result": "Auth required", "is_error": True}),
                stderr="",
            )

        err_adapter = ClaudeAdapter(which=lambda _: "/mock/claude", runner=err_runner)
        err_resp = err_adapter.invoke(_fake_req())
        self.assertEqual(err_resp.status, STATUS_ERROR)
        self.assertEqual(err_resp.error_code, "invalid_output")
        self.assertIn("Auth required", err_resp.error_message or "")

    def test_gemini_cli_error_exit_and_timeout(self) -> None:
        def fail_runner(argv, **kwargs):
            self.assertIn("--approval-mode=plan", argv)
            self.assertIn("--sandbox", argv)
            self.assertNotIn("--yolo", argv)
            self.assertNotIn("-y", argv)
            return subprocess.CompletedProcess(argv, 42, stdout="", stderr="Invalid prompt")

        adapter = GeminiAdapter(which=lambda _: "/mock/gemini", runner=fail_runner)
        self.assertEqual(adapter.probe().safety_profile, "plan_and_sandbox_unverified")
        self.assertFalse(adapter.probe().safety_verified)
        resp = adapter.invoke(_fake_req())
        self.assertEqual(resp.status, STATUS_ERROR)
        self.assertEqual(resp.error_code, "exit_42")
        self.assertIn("Invalid prompt", resp.error_message or "")

        def timeout_runner(argv, **kwargs):
            raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

        t_adapter = GeminiAdapter(which=lambda _: "/mock/gemini", runner=timeout_runner)
        t_resp = t_adapter.invoke(_fake_req())
        self.assertEqual(t_resp.status, STATUS_TIMEOUT)
        self.assertEqual(t_resp.error_code, "timeout")

    def test_codex_cli_passes_prompt_via_stdin_and_parses_jsonl(self) -> None:
        captured: dict[str, object] = {}

        def fake_runner(argv, **kwargs):
            captured["argv"] = argv
            captured["input"] = kwargs.get("input")
            captured["shell"] = kwargs.get("shell")
            jsonl = "\n".join(
                [
                    json.dumps({"type": "thread.started", "thread_id": "thr_123"}),
                    json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "Codex reply"}}),
                ]
            )
            return subprocess.CompletedProcess(argv, 0, stdout=jsonl, stderr="")

        adapter = CodexAdapter(which=lambda _: "/mock/codex", runner=fake_runner)
        resp = adapter.invoke(_fake_req("--dangerous-flag-looking-prompt"))
        self.assertEqual(resp.status, STATUS_COMPLETED)
        self.assertEqual(resp.content, "Codex reply")
        self.assertEqual(resp.raw_metadata["thread_id"], "thr_123")
        self.assertEqual(captured["argv"], ["/mock/codex", "exec", "--json", "--sandbox", "read-only", "-"])
        self.assertNotIn("workspace-write", captured["argv"])  # type: ignore[arg-type]
        self.assertNotIn("danger-full-access", captured["argv"])  # type: ignore[arg-type]
        self.assertEqual(captured["input"], "--dangerous-flag-looking-prompt")
        self.assertFalse(captured["shell"])
        self.assertEqual(adapter.probe().safety_profile, "read_only_sandbox_unverified")
        self.assertFalse(adapter.probe().safety_verified)

    def test_missing_cli_returns_unavailable(self) -> None:
        adapter = AntigravityAdapter(which=lambda _: None)
        resp = adapter.invoke(_fake_req())
        self.assertEqual(resp.status, STATUS_UNAVAILABLE)
        self.assertEqual(resp.error_code, "cli_missing")

    def test_chatgpt_reports_unsupported(self) -> None:
        adapter = ChatGPTUnsupportedAdapter()
        info = adapter.probe()
        self.assertEqual(info.availability, AVAILABILITY_UNSUPPORTED)
        resp = adapter.invoke(_fake_req())
        self.assertEqual(resp.status, STATUS_UNSUPPORTED)
        self.assertEqual(resp.error_code, "integration_unsupported")


if __name__ == "__main__":
    unittest.main()
