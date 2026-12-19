"""Unit tests for provider adapter interface, readiness schema, hard-disabled live paths, and CLI parsing."""

from __future__ import annotations

import json
import os
from pathlib import Path
import stat
import subprocess
import tempfile
import unittest
from unittest import mock

from nexus.__main__ import main as cli_main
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
    ExecutionPolicy,
    ProviderRequest,
    STATUS_DISABLED_POLICY,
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


def _create_sentinel_bin_dir(root: Path, marker_file: Path) -> Path:
    bin_dir = root / "bin"
    bin_dir.mkdir(parents=True, exist_ok=True)
    for name in ("agy", "claude", "gemini", "codex"):
        script = bin_dir / name
        script.write_text(
            f'#!/bin/sh\nprintf "%s\\n" "{name}" >> "{marker_file}"\nexit 0\n',
            encoding="utf-8",
        )
        script.chmod(script.stat().st_mode | stat.S_IXUSR)
    return bin_dir


class AdapterTests(unittest.TestCase):
    def test_default_registry_contains_five_honest_not_ready_providers(self) -> None:
        registry = build_default_registry(which=lambda _name: None)
        infos = registry.probe_all()
        ids = [i.id for i in infos]
        self.assertEqual(ids, ["antigravity", "claude", "gemini", "codex", "chatgpt"])
        expected_checks = {
            "supported_interface",
            "installation",
            "auth_and_entitlement",
            "no_overage_cost_guarantee",
            "tool_and_workspace_scope",
        }
        for info in infos:
            self.assertFalse(info.auth_verified)
            self.assertEqual(info.cost_policy, COST_UNKNOWN)
            self.assertFalse(info.is_test_only)
            self.assertFalse(info.readiness["ready"])
            self.assertFalse(info.readiness["live_invocation_allowed"])
            self.assertEqual(set(info.readiness["checks"].keys()), expected_checks)
            for check in info.readiness["checks"].values():
                self.assertFalse(check["verified"])
            if info.id == "chatgpt":
                self.assertEqual(info.availability, AVAILABILITY_UNSUPPORTED)
                self.assertFalse(info.supports_headless)
                self.assertEqual(info.readiness["overall_status"], "unsupported")
            else:
                self.assertEqual(info.availability, AVAILABILITY_MISSING_CLI)
                self.assertTrue(info.supports_headless)
                self.assertEqual(info.readiness["overall_status"], "not_ready")
                self.assertIn("hard-disabled", info.safety_note)
                self.assertNotIn("unless explicitly overridden", info.safety_note)

    def test_registry_extensibility_and_aliases(self) -> None:
        registry = build_default_registry(which=lambda _name: None)
        custom = TestOnlyFakeAdapter("custom-local", "Custom Local [TEST-ONLY]", aliases=("cl",))
        registry.register(custom)
        self.assertEqual(len(registry.list_ids()), 6)
        self.assertEqual(registry.resolve_id("AGY"), "antigravity")
        self.assertEqual(registry.resolve_id("cl"), "custom-local")
        with self.assertRaises(ValueError):
            registry.register(TestOnlyFakeAdapter("custom-local"))

    def test_available_binary_still_not_ready_and_unverified(self) -> None:
        adapter = AntigravityAdapter(which=lambda name: f"/opt/bin/{name}")
        info = adapter.probe()
        self.assertEqual(info.availability, AVAILABILITY_AVAILABLE)
        self.assertEqual(info.binary_path, "/opt/bin/agy")
        self.assertFalse(info.auth_verified)
        self.assertEqual(info.cost_policy, COST_UNKNOWN)
        self.assertEqual(info.readiness["overall_status"], "not_ready")
        self.assertFalse(info.readiness["ready"])
        self.assertFalse(info.readiness["live_invocation_allowed"])
        self.assertEqual(info.readiness["checks"]["installation"]["status"], "binary_found_unverified")
        self.assertEqual(info.readiness["checks"]["auth_and_entitlement"]["status"], "unverified")
        self.assertEqual(info.readiness["checks"]["no_overage_cost_guarantee"]["status"], "unverified")

    def test_direct_production_adapters_refuse_before_spawning_sentinel_binaries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            marker = root / "sentinel_ran.log"
            bin_dir = _create_sentinel_bin_dir(root, marker)

            def fail_if_called(*args, **kwargs):
                raise AssertionError(f"subprocess runner must NEVER be invoked: {args}")

            with mock.patch.dict(os.environ, {"PATH": f"{bin_dir}:{os.environ.get('PATH', '')}"}):
                for adapter_cls in (AntigravityAdapter, ClaudeAdapter, GeminiAdapter, CodexAdapter):
                    adapter = adapter_cls(runner=fail_if_called)
                    info = adapter.probe()
                    self.assertEqual(info.availability, AVAILABILITY_AVAILABLE)
                    self.assertFalse(info.readiness["ready"])
                    resp = adapter.invoke(_fake_req("Do not run"))
                    self.assertEqual(resp.status, STATUS_DISABLED_POLICY)
                    self.assertEqual(resp.error_code, "live_execution_hard_disabled")
                    self.assertFalse(resp.raw_metadata.get("subprocess_spawned"))

            self.assertFalse(marker.exists(), "Benign sentinel CLI executable must NEVER run!")

    def test_cli_rejects_removed_live_override_flags(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            marker = root / "cli_sentinel.log"
            bin_dir = _create_sentinel_bin_dir(root, marker)
            with mock.patch.dict(os.environ, {"PATH": f"{bin_dir}:{os.environ.get('PATH', '')}"}):
                for bad_args in (
                    ["--enable-live-providers"],
                    ["--allow-unverified-tool-safety"],
                    ["--allow-provider", "antigravity"],
                    ["--enable-live-providers", "--allow-unverified-tool-safety", "--allow-provider=claude"],
                ):
                    code = cli_main(bad_args)
                    self.assertEqual(code, 2, msg=f"Expected rejection for {bad_args}")
            self.assertFalse(marker.exists())

    def test_permissive_policy_overrides_are_rejected(self) -> None:
        with self.assertRaises(ValueError):
            ExecutionPolicy(allow_unknown_or_paid=True)
        with self.assertRaises(ValueError):
            ExecutionPolicy(allow_unverified_tool_safety=True)

        # Even bypassing __post_init__ must STILL fail closed in evaluate().
        policy = ExecutionPolicy()
        object.__setattr__(policy, "allow_unknown_or_paid", True)
        object.__setattr__(policy, "allow_unverified_tool_safety", True)
        info = AntigravityAdapter(which=lambda name: f"/mock/{name}").probe()
        allowed, code, _reason = policy.evaluate(info)
        self.assertFalse(allowed)
        self.assertEqual(code, "live_execution_hard_disabled")

    def test_antigravity_command_builder_and_json_parser(self) -> None:
        adapter = AntigravityAdapter(which=lambda name: f"/mock/bin/{name}")
        argv, stdin_text = adapter.build_command("/mock/bin/agy", "What is git rebase?; rm -rf /")
        self.assertEqual(
            argv,
            ["/mock/bin/agy", "--sandbox", "-p", "What is git rebase?; rm -rf /", "--output-format", "json"],
        )
        self.assertNotIn("--dangerously-skip-permissions", argv)
        self.assertIsNone(stdin_text)
        content, model, meta = adapter.parse_output(
            json.dumps({"response": "Rebase replays commits.", "model": "gemini-test"}), ""
        )
        self.assertEqual(content, "Rebase replays commits.")
        self.assertEqual(model, "gemini-test")
        self.assertEqual(meta["output_format"], "json")

    def test_claude_command_builder_and_parser(self) -> None:
        adapter = ClaudeAdapter(which=lambda _: "/mock/claude")
        argv, stdin_text = adapter.build_command("/mock/claude", "hello")
        self.assertIn("--permission-mode", argv)
        self.assertIn("dontAsk", argv)
        self.assertIn("--disallowedTools", argv)
        self.assertNotIn("bypassPermissions", argv)
        self.assertNotIn("--dangerously-skip-permissions", argv)
        self.assertIsNone(stdin_text)
        content, _model, meta = adapter.parse_output(
            json.dumps({"type": "result", "result": "Claude answer", "is_error": False, "session_id": "s1"}),
            "",
        )
        self.assertEqual(content, "Claude answer")
        self.assertEqual(meta["session_id"], "s1")
        with self.assertRaises(ValueError):
            adapter.parse_output(
                json.dumps({"type": "result", "result": "Auth required", "is_error": True}),
                "",
            )

    def test_gemini_command_builder_and_parser(self) -> None:
        adapter = GeminiAdapter(which=lambda _: "/mock/gemini")
        argv, stdin_text = adapter.build_command("/mock/gemini", "hello")
        self.assertIn("--approval-mode=plan", argv)
        self.assertIn("--sandbox", argv)
        self.assertNotIn("--yolo", argv)
        self.assertNotIn("-y", argv)
        self.assertIsNone(stdin_text)
        content, _model, meta = adapter.parse_output(json.dumps({"response": "Gemini reply"}), "")
        self.assertEqual(content, "Gemini reply")
        self.assertEqual(meta["output_format"], "json")
        with self.assertRaises(ValueError):
            adapter.parse_output(json.dumps({"error": {"message": "Bad input"}}), "")

    def test_codex_command_builder_and_jsonl_parser(self) -> None:
        adapter = CodexAdapter(which=lambda _: "/mock/codex")
        argv, stdin_text = adapter.build_command("/mock/codex", "--dangerous-flag-looking-prompt")
        self.assertEqual(argv, ["/mock/codex", "exec", "--json", "--sandbox", "read-only", "-"])
        self.assertNotIn("workspace-write", argv)
        self.assertNotIn("danger-full-access", argv)
        self.assertEqual(stdin_text, "--dangerous-flag-looking-prompt")
        jsonl = "\n".join(
            [
                json.dumps({"type": "thread.started", "thread_id": "thr_123"}),
                json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "Codex reply"}}),
            ]
        )
        content, _model, meta = adapter.parse_output(jsonl, "")
        self.assertEqual(content, "Codex reply")
        self.assertEqual(meta["thread_id"], "thr_123")

    def test_chatgpt_reports_unsupported(self) -> None:
        adapter = ChatGPTUnsupportedAdapter()
        info = adapter.probe()
        self.assertEqual(info.availability, AVAILABILITY_UNSUPPORTED)
        self.assertEqual(info.readiness["overall_status"], "unsupported")
        self.assertFalse(info.readiness["ready"])
        resp = adapter.invoke(_fake_req())
        self.assertEqual(resp.status, STATUS_UNSUPPORTED)
        self.assertEqual(resp.error_code, "integration_unsupported")


if __name__ == "__main__":
    unittest.main()
