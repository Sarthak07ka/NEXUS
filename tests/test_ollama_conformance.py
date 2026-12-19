"""Rehearse the proposed Ollama API handoff with no server or real models."""

from dataclasses import replace
import json
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import Mock, patch

from nexus.adapters import build_default_registry
from nexus.apple_local import _AppleLocalAdapter
from nexus.models import ExecutionPolicy, ProviderRequest, ProviderResponse, sha256_text
from nexus.ollama_candidate import (
    MAX_ANSWER_BYTES,
    MAX_PROMPT_BYTES,
    MAX_RESPONSE_BYTES,
    MODEL,
    OllamaCandidateAdapter,
    OllamaContractError,
    decode_answer,
    encode_assignment,
)
from nexus.orchestrator import DispatchError, NexusOrchestrator
from nexus.store import NexusStore, StaleAssignmentError
from nexus.testing.fake_adapters import TestOnlyFakeAdapter


def synthetic_reply(**fields):
    return json.dumps({
        "model": MODEL, "done": True, "done_reason": "stop",
        "response": "Ollama synthetic answer", **fields,
    }).encode()


class OfflineOllamaAdapter(TestOnlyFakeAdapter):
    """Exercise the real pure codec with an in-memory transport."""

    def __init__(self, transport):
        super().__init__("ollama-local", "Ollama candidate [TEST ONLY]")
        self.transport = transport

    def invoke(self, request):
        try:
            body, timeout = encode_assignment(request)
            final_answer = decode_answer(self.transport(body, timeout))
        except TimeoutError:
            return ProviderResponse(
                self.provider_id, "timeout", error_code="offline_timeout",
                error_message="The synthetic transport timed out.",
            )
        except OllamaContractError as exc:
            return ProviderResponse(
                self.provider_id, "error", error_code="offline_contract_error", error_message=str(exc),
            )
        return ProviderResponse(self.provider_id, "completed", content=final_answer, model="qwen3:4b-fixture")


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
        def respond(body, timeout):
            barrier.wait()
            if mode == "timeout":
                raise TimeoutError("SYNTHETIC_PRIVATE_DETAIL")
            if mode == "reasoning":
                return synthetic_reply(thinking="SYNTHETIC_PRIVATE_DETAIL")
            return synthetic_reply()

        self.mock_transport = Mock(side_effect=respond)
        self.ollama = OfflineOllamaAdapter(self.mock_transport)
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
        body, timeout = self.mock_transport.call_args.args
        self.assertEqual(timeout, 60)
        envelope = json.loads(body)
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

    def test_rejected_reasoning_never_enters_conversation_history(self):
        self.register_fakes(mode="reasoning")
        dispatch = self.submit(self.engine.preview_assignments(self.cid, self.tasks))
        self.assertEqual(dispatch["run"]["status"], "partial")
        results = {row["provider_id"]: row for row in dispatch["results"]}
        self.assertEqual(results["ollama-local"]["error_code"], "offline_contract_error")
        self.assertEqual(results["apple-local"]["status"], "completed")
        self.assertNotIn("SYNTHETIC_PRIVATE_DETAIL", repr(self.store.list_messages(self.cid)))
        preview = self.engine.preview_assignments(self.cid, self.tasks)
        self.assertNotIn("SYNTHETIC_PRIVATE_DETAIL", repr(preview))

    def test_manually_registered_production_candidate_and_direct_call_are_blocked(self):
        candidate = OllamaCandidateAdapter()
        self.registry.register(candidate)
        self.assertFalse(candidate.probe().readiness["live_invocation_allowed"])
        tasks = {"ollama-local": "Synthetic assignment"}
        preview = self.engine.preview_assignments(self.cid, tasks)
        result = self.submit(preview, tasks)["results"][0]
        self.assertEqual(result["status"], "disabled_policy")
        self.assertEqual(result["error_code"], "ollama_live_hard_disabled")
        direct = candidate.invoke(contract_request("Synthetic assignment"))
        self.assertEqual(direct.status, "disabled_policy")
        self.assertEqual(direct.content, "")
        self.spawn.assert_not_called()
        self.socket.assert_not_called()


def contract_request(prompt):
    return ProviderRequest(
        "request", "conversation", "run", prompt, 120, kind="assignments",
        metadata={
            "assignment_fingerprint": "a" * 64,
            "outgoing_prompt_sha256": sha256_text(prompt),
        },
    )


class OllamaCodecTests(unittest.TestCase):
    def test_encoder_uses_only_exact_prompt_and_fixed_settings(self):
        request = contract_request(" \tLiteral <think> text é\n ")
        request.metadata["workspace"] = "PRIVATE"
        request.context_messages.append({"content": "PRIVATE"})
        body, timeout = encode_assignment(request)
        self.assertEqual(json.loads(body)["prompt"], request.prompt)
        self.assertNotIn(b"PRIVATE", body)
        self.assertEqual(timeout, 60)

    def test_encoder_rejects_wrong_mode_hash_or_bounds(self):
        request = contract_request("Synthetic task")
        invalid = [
            replace(request, kind="handoff"),
            replace(request, metadata={"outgoing_prompt_sha256": sha256_text(request.prompt)}),
            replace(request, prompt="Changed"),
            replace(request, timeout_seconds=float("nan")),
            contract_request(""),
            contract_request("é" * MAX_PROMPT_BYTES),
        ]
        for case in invalid:
            with self.subTest(case=case.kind), self.assertRaises(OllamaContractError):
                encode_assignment(case)
        body, _ = encode_assignment(contract_request("x" * MAX_PROMPT_BYTES))
        self.assertEqual(len(json.loads(body)["prompt"]), MAX_PROMPT_BYTES)

    def test_decoder_rejects_unexpected_or_oversized_responses(self):
        invalid = [
            b"", b"\xff", b"{}{}", b'{"model":"x","model":"y"}',
            b" " * (MAX_RESPONSE_BYTES + 1),
            synthetic_reply(model="unexpected"),
            synthetic_reply(done=1),
            synthetic_reply(done_reason="length"),
            synthetic_reply(tool_calls=[]),
            synthetic_reply(context=[1]),
            synthetic_reply(thinking="PRIVATE"),
            synthetic_reply(response="<think>PRIVATE</think> answer"),
            synthetic_reply(response=" "),
            synthetic_reply(response="\ud800"),
            synthetic_reply(response="é" * MAX_ANSWER_BYTES),
            synthetic_reply(eval_count=257),
            synthetic_reply(eval_count=True),
        ]
        for index, response in enumerate(invalid):
            with self.subTest(index=index), self.assertRaises(OllamaContractError) as error:
                decode_answer(response)
            self.assertNotIn("PRIVATE", str(error.exception))
        self.assertEqual(
            decode_answer(synthetic_reply(response=" Final answer.\n", eval_count=8, thinking="")),
            " Final answer.\n",
        )
