"""Rehearse the proposed Ollama API handoff with no server or real models."""

import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import Mock, patch

from nexus.adapters import build_default_registry
from nexus.apple_local import _AppleLocalAdapter
from nexus.models import ExecutionPolicy, sha256_text
from nexus.orchestrator import DispatchError, NexusOrchestrator
from nexus.store import NexusStore, StaleAssignmentError
from nexus.testing.fake_adapters import TestOnlyFakeAdapter


class OllamaConformanceRehearsal(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.store = NexusStore(root / "synthetic.db")
        self.addCleanup(self.store.close)
        self.spawn = self.enterContext(patch("subprocess.run", side_effect=AssertionError("Unexpected process")))
        self.socket = self.enterContext(patch("socket.socket", side_effect=AssertionError("Unexpected socket")))
        self.registry = build_default_registry(which=lambda _: "/synthetic/cli")
        self.policy = ExecutionPolicy(allow_test_adapters=True)
        self.engine = NexusOrchestrator(store=self.store, registry=self.registry, policy=self.policy)
        self.cid = self.store.create_conversation("Synthetic conformance rehearsal")["id"]
        self.tasks = {"apple-local": "APPLE_ONLY π", "ollama-local": "OLLAMA_ONLY é\nSecond line"}

    def register_fakes(self, mode="ok"):
        barrier = threading.Barrier(2, timeout=3)
        apple = _AppleLocalAdapter(Path("/synthetic/apple-helper"))

        def apple_runner(operation, payload, timeout):
            if operation == "probe":
                return subprocess.CompletedProcess([], 0, b"")
            barrier.wait()
            return subprocess.CompletedProcess([], 0, b"Apple synthetic answer")

        self.apple_runner = self.enterContext(patch.object(apple, "_run", side_effect=apple_runner))
        self.mock_transport = Mock()

        def capture_api_request(request):
            # Proposed raw API envelope only. This fake knows nothing about model tokens or templates.
            self.mock_transport(json.dumps({
                "model": "qwen3:4b",
                "prompt": request.prompt,
                "raw": True,
                "stream": False,
                "options": {"num_predict": 256},
            }).encode())
            barrier.wait()

        self.ollama = TestOnlyFakeAdapter(
            "ollama-local", "Ollama candidate [TEST ONLY]", mode=mode,
            on_invoke=capture_api_request, response_text="Ollama synthetic answer",
        )
        self.registry.register(apple)
        self.registry.register(self.ollama)

    def submit(self, preview, tasks=None):
        return self.engine.dispatch_assignments(
            conversation_id=self.cid,
            assignments=self.tasks if tasks is None else tasks,
            expected_context_fingerprint=preview["context_fingerprint"],
            expected_assignment_fingerprint=preview["assignment_fingerprint"],
            wait=True,
        )

    def test_candidate_has_no_default_route_and_fake_cannot_run_under_production_policy(self):
        self.assertIsNone(self.registry.get("ollama-local"))
        with self.assertRaisesRegex(DispatchError, "Unknown provider"):
            self.engine.preview_assignments(self.cid, {"ollama-local": "Test"})
        self.register_fakes()
        self.assertFalse(ExecutionPolicy().evaluate(self.ollama.probe())[0])
        for pid in ("chatgpt", "codex", "antigravity", "gemini", "claude"):
            self.assertFalse(self.policy.evaluate(self.registry.get(pid).probe())[0])
        self.apple_runner.assert_not_called()
        self.mock_transport.assert_not_called()
        self.spawn.assert_not_called()
        self.socket.assert_not_called()

    def test_concurrent_raw_api_handoff_matches_preview_with_independent_attribution(self):
        self.register_fakes()
        self.store.add_message(
            conversation_id=self.cid, role="user", sender_id="user", sender_name="You",
            content="DISCLOSED_HISTORY includes a literal <think>quoted user text</think>.",
            metadata={"workspace": "HIDDEN_WORKSPACE"},
        )
        preview = self.engine.preview_assignments(self.cid, self.tasks)
        per_target = {row["provider_id"]: row for row in preview["per_target"]}
        dispatch = self.submit(preview)
        results = {row["provider_id"]: row for row in dispatch["results"]}

        self.mock_transport.assert_called_once()
        envelope = json.loads(self.mock_transport.call_args.args[0])
        self.assertEqual(envelope, {
            "model": "qwen3:4b",
            "prompt": per_target["ollama-local"]["outgoing_prompt"],
            "raw": True,
            "stream": False,
            "options": {"num_predict": 256},
        })
        self.assertEqual(sha256_text(envelope["prompt"]), per_target["ollama-local"]["outgoing_sha256"])
        self.assertIn("DISCLOSED_HISTORY", envelope["prompt"])
        self.assertIn("<think>quoted user text</think>", envelope["prompt"])
        self.assertNotIn("APPLE_ONLY", envelope["prompt"])
        self.assertNotIn("HIDDEN_WORKSPACE", envelope["prompt"])
        self.apple_runner.assert_any_call("respond", per_target["apple-local"]["outgoing_prompt"].encode(), 60)
        self.assertNotIn("OLLAMA_ONLY", per_target["apple-local"]["outgoing_prompt"])

        self.assertEqual(dispatch["run"]["status"], "completed")
        self.assertEqual({row["status"] for row in results.values()}, {"completed"})
        for pid, result in results.items():
            message = self.store.get_message(result["response_message_id"])
            self.assertEqual(message["sender_id"], pid)
            self.assertEqual(message["metadata"]["outgoing_prompt_sha256"], per_target[pid]["outgoing_sha256"])
        self.spawn.assert_not_called()
        self.socket.assert_not_called()

    def test_stale_task_and_history_never_reach_either_model(self):
        self.register_fakes()
        preview = self.engine.preview_assignments(self.cid, self.tasks)
        with self.assertRaises(StaleAssignmentError):
            self.submit(preview, {**self.tasks, "ollama-local": "EDITED"})
        self.store.add_message(
            conversation_id=self.cid, role="user", sender_id="user", sender_name="You", content="NEW_HISTORY",
        )
        events = self.store.list_events(self.cid)
        with self.assertRaises(StaleAssignmentError):
            self.submit(preview)
        self.assertEqual(self.store.list_events(self.cid), events)
        self.assertEqual(len(self.store.list_messages(self.cid)), 1)
        self.assertEqual(self.store.list_runs(self.cid), [])
        self.apple_runner.assert_not_called()
        self.mock_transport.assert_not_called()
        self.spawn.assert_not_called()
        self.socket.assert_not_called()

    def test_candidate_timeout_does_not_cancel_apple(self):
        self.register_fakes(mode="timeout")
        dispatch = self.submit(self.engine.preview_assignments(self.cid, self.tasks))
        self.assertEqual(dispatch["run"]["status"], "partial")
        self.assertEqual(
            {row["provider_id"]: row["status"] for row in dispatch["results"]},
            {"apple-local": "completed", "ollama-local": "timeout"},
        )
        self.mock_transport.assert_called_once()
        self.spawn.assert_not_called()
        self.socket.assert_not_called()
