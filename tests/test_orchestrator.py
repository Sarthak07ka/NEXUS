"""Integration tests for concurrent dispatch, policy gating, and handoff provenance."""

from __future__ import annotations

from pathlib import Path
import tempfile
import threading
import unittest

from nexus.adapters import AdapterRegistry, AntigravityAdapter, build_default_registry
from nexus.models import (
    ExecutionPolicy,
    STATUS_COMPLETED,
    STATUS_DISABLED_POLICY,
    STATUS_ERROR,
    STATUS_TIMEOUT,
    STATUS_UNAVAILABLE,
    STATUS_UNSUPPORTED,
    sha256_text,
)
from nexus.orchestrator import DispatchError, NexusOrchestrator
from nexus.store import NexusStore, StaleAssignmentError, StaleContextError
from nexus.testing.fake_adapters import TestOnlyFakeAdapter


class OrchestratorTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.store = NexusStore(Path(self._tmp.name) / "nexus.db")

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def _fp(self, orch: NexusOrchestrator, conv_id: str) -> str:
        return orch.preview_context(conv_id)["context_fingerprint"]

    def test_default_policy_blocks_missing_unsupported_and_even_present_unknown_cost_cli(self) -> None:
        # Pretend `agy` binary exists, while others are missing and ChatGPT is unsupported.
        def fake_which(name: str) -> str | None:
            return "/mock/bin/agy" if name == "agy" else None

        called = False

        def guard_runner(argv, **kwargs):
            nonlocal called
            called = True
            raise AssertionError("Subprocess runner must NEVER execute under default policy!")

        registry = build_default_registry(which=fake_which, runner=guard_runner)
        orch = NexusOrchestrator(store=self.store, registry=registry, policy=ExecutionPolicy())
        conv = self.store.create_conversation("Policy check")

        out = orch.dispatch_prompt(
            conversation_id=conv["id"],
            prompt="Hello all 5 providers",
            targets=["antigravity", "claude", "gemini", "codex", "chatgpt"],
            expected_context_fingerprint=self._fp(orch, conv["id"]),
            wait=True,
        )
        self.assertFalse(called)
        self.assertEqual(out["run"]["status"], "failed")
        by_id = {r["provider_id"]: r for r in out["results"]}
        self.assertEqual(by_id["antigravity"]["status"], STATUS_DISABLED_POLICY)
        self.assertEqual(by_id["antigravity"]["error_code"], "policy_disabled_by_default")
        self.assertEqual(by_id["claude"]["status"], STATUS_UNAVAILABLE)
        self.assertEqual(by_id["gemini"]["status"], STATUS_UNAVAILABLE)
        self.assertEqual(by_id["codex"]["status"], STATUS_UNAVAILABLE)
        self.assertEqual(by_id["chatgpt"]["status"], STATUS_UNSUPPORTED)

    def test_opt_in_requires_allowlist_and_unverified_safety_opt_in(self) -> None:
        invoked: list[str] = []

        def fake_runner(argv, **kwargs):
            invoked.append(argv[0])
            raise RuntimeError("Should never execute without safety opt-in")

        registry = AdapterRegistry([AntigravityAdapter(which=lambda _: "/mock/agy", runner=fake_runner)])
        # Even with allow_unknown_or_paid=True AND provider allowlisted, fail closed on unverified CLI safety!
        policy_no_safety = ExecutionPolicy(
            allow_unknown_or_paid=True,
            allow_unverified_tool_safety=False,
            allowed_providers=frozenset({"antigravity"}),
        )
        orch_safe = NexusOrchestrator(store=self.store, registry=registry, policy=policy_no_safety)
        conv = self.store.create_conversation("Safety fail-closed check")
        out_safe = orch_safe.dispatch_prompt(
            conversation_id=conv["id"],
            prompt="hi",
            targets=["antigravity"],
            expected_context_fingerprint=self._fp(orch_safe, conv["id"]),
            wait=True,
        )
        self.assertEqual(invoked, [])
        self.assertEqual(out_safe["results"][0]["status"], STATUS_DISABLED_POLICY)
        self.assertEqual(out_safe["results"][0]["error_code"], "cli_safety_unverified")

        # When safety opt-in IS enabled, allowlist is still enforced.
        policy_wrong_allow = ExecutionPolicy(
            allow_unknown_or_paid=True,
            allow_unverified_tool_safety=True,
            allowed_providers=frozenset({"claude"}),
        )
        orch_allow = NexusOrchestrator(store=self.store, registry=registry, policy=policy_wrong_allow)
        out_allow = orch_allow.dispatch_prompt(
            conversation_id=conv["id"],
            prompt="hi",
            targets=["antigravity"],
            expected_context_fingerprint=self._fp(orch_allow, conv["id"]),
            wait=True,
        )
        self.assertEqual(invoked, [])
        self.assertEqual(out_allow["results"][0]["status"], STATUS_DISABLED_POLICY)
        self.assertEqual(out_allow["results"][0]["error_code"], "provider_not_allowlisted")

    def test_six_providers_run_genuinely_concurrently_no_two_agent_limit(self) -> None:
        # Barrier(6) will ONLY succeed if all 6 adapters execute simultaneously in parallel!
        barrier = threading.Barrier(6, timeout=3.0)
        adapters = [
            TestOnlyFakeAdapter(f"p{i}", f"Provider {i} [TEST-ONLY]", barrier=barrier, response_text=f"Reply {i}")
            for i in range(1, 7)
        ]
        registry = AdapterRegistry(adapters)
        policy = ExecutionPolicy(allow_test_adapters=True, max_concurrent_workers=8)
        orch = NexusOrchestrator(store=self.store, registry=registry, policy=policy)
        conv = self.store.create_conversation("Six concurrent")

        out = orch.dispatch_prompt(
            conversation_id=conv["id"],
            prompt="Run all six concurrently",
            targets=[f"p{i}" for i in range(1, 7)],
            expected_context_fingerprint=self._fp(orch, conv["id"]),
            wait=True,
        )
        self.assertEqual(out["run"]["status"], "completed")
        self.assertEqual(len(out["results"]), 6)
        self.assertTrue(all(r["status"] == STATUS_COMPLETED for r in out["results"]))

        snap = self.store.get_conversation_snapshot(conv["id"])
        assert snap is not None
        assistant_msgs = [m for m in snap["messages"] if m["role"] == "assistant"]
        self.assertEqual(len(assistant_msgs), 6)
        self.assertEqual({m["sender_id"] for m in assistant_msgs}, {f"p{i}" for i in range(1, 7)})

    def test_partial_failure_isolation(self) -> None:
        adapters = [
            TestOnlyFakeAdapter("ok1", mode="ok", response_text="All good 1"),
            TestOnlyFakeAdapter("ok2", mode="ok", response_text="All good 2"),
            TestOnlyFakeAdapter("err1", mode="error"),
            TestOnlyFakeAdapter("to1", mode="timeout"),
            TestOnlyFakeAdapter("boom1", mode="exception"),
        ]
        registry = AdapterRegistry(adapters)
        orch = NexusOrchestrator(
            store=self.store,
            registry=registry,
            policy=ExecutionPolicy(allow_test_adapters=True),
        )
        conv = self.store.create_conversation("Fault isolation")
        out = orch.dispatch_prompt(
            conversation_id=conv["id"],
            prompt="Test faults",
            targets=["ok1", "ok2", "err1", "to1", "boom1"],
            expected_context_fingerprint=self._fp(orch, conv["id"]),
            wait=True,
        )
        self.assertEqual(out["run"]["status"], "partial")
        by_id = {r["provider_id"]: r for r in out["results"]}
        self.assertEqual(by_id["ok1"]["status"], STATUS_COMPLETED)
        self.assertEqual(by_id["ok2"]["status"], STATUS_COMPLETED)
        self.assertEqual(by_id["err1"]["status"], STATUS_ERROR)
        self.assertEqual(by_id["to1"]["status"], STATUS_TIMEOUT)
        self.assertEqual(by_id["boom1"]["status"], STATUS_ERROR)
        self.assertEqual(by_id["boom1"]["error_code"], "adapter_exception")

    def test_mention_parsing_ignores_emails_and_deduplicates(self) -> None:
        adapters = [
            TestOnlyFakeAdapter("antigravity", aliases=("agy",)),
            TestOnlyFakeAdapter("claude"),
            TestOnlyFakeAdapter("gemini"),
        ]
        orch = NexusOrchestrator(
            store=self.store,
            registry=AdapterRegistry(adapters),
            policy=ExecutionPolicy(allow_test_adapters=True),
        )
        found = orch.parse_mentions("Ask @agy, @antigravity, @claude, and email user@gemini.com please")
        self.assertEqual(found, ["antigravity", "claude"])

        conv = self.store.create_conversation("Mentions")
        with self.assertRaises(DispatchError):
            orch.dispatch_prompt(conversation_id=conv["id"], prompt="No targets here", targets=[])
        with self.assertRaises(DispatchError):
            orch.dispatch_prompt(conversation_id=conv["id"], prompt="Bad target", targets=["nonexistent"])

    def test_targeted_handoff_provenance_and_multihop_chain(self) -> None:
        a = TestOnlyFakeAdapter("alpha", "Alpha [TEST-ONLY]", response_text="Alpha analysis payload")
        b = TestOnlyFakeAdapter("beta", "Beta [TEST-ONLY]", response_text="Beta critique")
        c = TestOnlyFakeAdapter("gamma", "Gamma [TEST-ONLY]", response_text="Gamma synthesis")
        d = TestOnlyFakeAdapter("delta", "Delta [TEST-ONLY]", response_text="Delta verification")
        orch = NexusOrchestrator(
            store=self.store,
            registry=AdapterRegistry([a, b, c, d]),
            policy=ExecutionPolicy(allow_test_adapters=True),
        )
        conv = self.store.create_conversation("Handoff chain")
        initial = orch.dispatch_prompt(
            conversation_id=conv["id"],
            prompt="Start",
            targets=["alpha"],
            expected_context_fingerprint=self._fp(orch, conv["id"]),
            wait=True,
        )
        alpha_msg_id = initial["results"][0]["response_message_id"]

        # Hop 1: hand off Alpha's message to 3 targets concurrently.
        hop1 = orch.dispatch_handoff(
            conversation_id=conv["id"],
            source_message_id=alpha_msg_id,
            targets=["beta", "gamma", "delta"],
            instruction="Critique Alpha's claim independently.",
            wait=True,
        )
        self.assertEqual(hop1["run"]["status"], "completed")
        prov1 = hop1["provenance"]
        self.assertEqual(prov1["source_message_id"], alpha_msg_id)
        self.assertEqual(prov1["source_provider_id"], "alpha")
        self.assertEqual(prov1["source_content_sha256"], sha256_text("Alpha analysis payload"))
        self.assertEqual(prov1["chain_depth"], 1)

        # Verify target adapters received attributed envelope marking quoted source as data.
        self.assertEqual(len(b.calls), 1)
        self.assertIn("[NEXUS HANDOFF ENVELOPE]", b.calls[0].prompt)
        self.assertIn("Source message ID: " + alpha_msg_id, b.calls[0].prompt)
        self.assertIn("Alpha analysis payload", b.calls[0].prompt)
        self.assertIn("Critique Alpha's claim independently.", b.calls[0].prompt)

        # Hop 2: hand off Beta's response back to Alpha — chain depth becomes 2.
        beta_msg_id = next(r["response_message_id"] for r in hop1["results"] if r["provider_id"] == "beta")
        hop2 = orch.dispatch_handoff(
            conversation_id=conv["id"],
            source_message_id=beta_msg_id,
            targets=["alpha"],
            instruction="Respond to Beta's critique.",
            wait=True,
        )
        prov2 = hop2["provenance"]
        self.assertEqual(prov2["chain_depth"], 2)
        self.assertEqual([link["sender_id"] for link in prov2["chain"]], ["alpha", "beta"])

    def test_multiturn_context_attribution_and_exclusions(self) -> None:
        alpha = TestOnlyFakeAdapter("alpha", "Alpha [TEST-ONLY]", response_text="Alpha completed fact 1")
        beta = TestOnlyFakeAdapter("beta", "Beta [TEST-ONLY]", mode="error")
        gamma = TestOnlyFakeAdapter("gamma", "Gamma [TEST-ONLY]", mode="timeout")
        # Unavailable provider simulated via non-test real missing CLI or direct store message.
        orch = NexusOrchestrator(
            store=self.store,
            registry=AdapterRegistry([alpha, beta, gamma]),
            policy=ExecutionPolicy(allow_test_adapters=True),
        )
        conv = self.store.create_conversation("Multi-turn context")

        # Turn 1: empty prior context.
        t1 = orch.dispatch_prompt(
            conversation_id=conv["id"],
            prompt="First question",
            targets=["alpha", "beta", "gamma"],
            expected_context_fingerprint=self._fp(orch, conv["id"]),
            wait=True,
        )
        self.assertEqual(t1["context_snapshot"]["included_count"], 0)
        self.assertEqual(alpha.calls[0].prompt, "First question")
        self.assertEqual(alpha.calls[0].context_messages, [])

        # Inject a blocked policy message into history to verify exclusion.
        self.store.add_message(
            conversation_id=conv["id"],
            role="assistant",
            sender_id="blocked_cli",
            sender_name="Blocked CLI",
            content="SHOULD_NOT_APPEAR_BLOCKED",
            status="disabled_policy",
        )
        self.store.add_message(
            conversation_id=conv["id"],
            role="assistant",
            sender_id="missing_cli",
            sender_name="Missing CLI",
            content="SHOULD_NOT_APPEAR_MISSING",
            status="unavailable",
        )

        # Turn 2: sees ONLY Turn 1's completed user prompt + Alpha's completed reply, attributed.
        t2 = orch.dispatch_prompt(
            conversation_id=conv["id"],
            prompt="Follow-up question",
            targets=["alpha"],
            expected_context_fingerprint=self._fp(orch, conv["id"]),
            wait=True,
        )
        snap = t2["context_snapshot"]
        self.assertEqual(snap["included_count"], 2)
        self.assertEqual(snap["excluded_count"], 4)
        self.assertEqual(
            snap["excluded_by_status"],
            {"error": 1, "timeout": 1, "disabled_policy": 1, "unavailable": 1},
        )
        req2 = alpha.calls[1]
        self.assertEqual([m["sender_id"] for m in req2.context_messages], ["user", "alpha"])
        self.assertIn("[NEXUS CONVERSATION CONTEXT SNAPSHOT]", req2.prompt)
        self.assertIn("First question", req2.prompt)
        self.assertIn("Alpha completed fact 1", req2.prompt)
        self.assertIn("from=Alpha [TEST-ONLY] (alpha)", req2.prompt)
        self.assertIn("sha256=" + sha256_text("Alpha completed fact 1")[:12], req2.prompt)
        self.assertIn("[CURRENT USER PROMPT]\nFollow-up question", req2.prompt)
        self.assertNotIn("Simulated error", req2.prompt)
        self.assertNotIn("Simulated timeout", req2.prompt)
        self.assertNotIn("SHOULD_NOT_APPEAR_BLOCKED", req2.prompt)
        self.assertNotIn("SHOULD_NOT_APPEAR_MISSING", req2.prompt)

    def test_context_snapshot_deterministic_bounds_and_truncation(self) -> None:
        alpha = TestOnlyFakeAdapter("alpha", "Alpha [TEST-ONLY]", response_text="OK")
        orch = NexusOrchestrator(
            store=self.store,
            registry=AdapterRegistry([alpha]),
            policy=ExecutionPolicy(
                allow_test_adapters=True,
                max_context_messages=3,
                max_context_chars=120,
                max_context_message_chars=50,
            ),
        )
        conv = self.store.create_conversation("Bounds")
        long_text = "L" * 200
        self.store.add_message(
            conversation_id=conv["id"], role="user", sender_id="user", sender_name="You", content="oldest-1"
        )
        self.store.add_message(
            conversation_id=conv["id"], role="assistant", sender_id="alpha", sender_name="Alpha", content="oldest-2"
        )
        m_long = self.store.add_message(
            conversation_id=conv["id"], role="user", sender_id="user", sender_name="You", content=long_text
        )
        m_recent1 = self.store.add_message(
            conversation_id=conv["id"], role="assistant", sender_id="alpha", sender_name="Alpha", content="recent-reply-1"
        )
        m_recent2 = self.store.add_message(
            conversation_id=conv["id"], role="user", sender_id="user", sender_name="You", content="recent-user-2"
        )

        out = orch.dispatch_prompt(
            conversation_id=conv["id"],
            prompt="Final",
            targets=["alpha"],
            expected_context_fingerprint=self._fp(orch, conv["id"]),
            wait=True,
        )
        snap = out["context_snapshot"]
        self.assertEqual(snap["included_count"], 3)
        self.assertEqual(snap["omitted_for_bounds"], 2)
        self.assertLessEqual(snap["total_chars"], 120)
        self.assertEqual(snap["included_message_ids"], [m_long["id"], m_recent1["id"], m_recent2["id"]])

        ctx = alpha.calls[0].context_messages
        self.assertTrue(ctx[0]["truncated"])
        self.assertEqual(ctx[0]["original_chars"], 200)
        self.assertEqual(ctx[0]["included_chars"], 50)
        # Hash must still match the full durable message content.
        self.assertEqual(ctx[0]["content_sha256"], sha256_text(long_text))
        self.assertNotIn("oldest-1", alpha.calls[0].prompt)
        self.assertNotIn("oldest-2", alpha.calls[0].prompt)

    def test_concurrent_dispatch_does_not_leak_later_results_into_snapshot(self) -> None:
        a_started = threading.Event()
        release_a = threading.Event()

        def on_a_invoke(_req):
            a_started.set()
            release_a.wait(timeout=3.0)

        slow_a = TestOnlyFakeAdapter(
            "slow_a",
            "Slow A [TEST-ONLY]",
            response_text="LATE_RESULT_FROM_A",
            on_invoke=on_a_invoke,
        )
        fast_b = TestOnlyFakeAdapter(
            "fast_b",
            "Fast B [TEST-ONLY]",
            response_text="FAST_RESULT_FROM_B",
        )
        orch = NexusOrchestrator(
            store=self.store,
            registry=AdapterRegistry([slow_a, fast_b]),
            policy=ExecutionPolicy(allow_test_adapters=True),
        )
        conv = self.store.create_conversation("Concurrency isolation")
        self.store.add_message(
            conversation_id=conv["id"], role="user", sender_id="user", sender_name="You", content="Baseline turn"
        )

        # Start slow Run A asynchronously.
        run_a = orch.dispatch_prompt(
            conversation_id=conv["id"],
            prompt="Prompt A",
            targets=["slow_a"],
            expected_context_fingerprint=self._fp(orch, conv["id"]),
            wait=False,
        )
        self.assertTrue(a_started.wait(timeout=2.0))

        # While Run A is still paused in-flight, run fast Run B synchronously.
        run_b = orch.dispatch_prompt(
            conversation_id=conv["id"],
            prompt="Prompt B",
            targets=["fast_b"],
            expected_context_fingerprint=self._fp(orch, conv["id"]),
            wait=True,
        )

        # Release Run A so it writes its result AFTER Run B already finished.
        release_a.set()
        orch.wait_for_idle(timeout=3.0)

        # Run A's snapshot must NOT see Prompt B or Fast B's reply.
        self.assertNotIn("Prompt B", slow_a.calls[0].prompt)
        self.assertNotIn("FAST_RESULT_FROM_B", slow_a.calls[0].prompt)
        self.assertEqual(len(slow_a.calls[0].context_messages), 1)
        self.assertEqual(slow_a.calls[0].context_messages[0]["content"], "Baseline turn")

        # Run B's snapshot sees Baseline + Prompt A (committed before B's cutoff),
        # and does NOT see Run A's late result.
        self.assertNotIn("LATE_RESULT_FROM_A", fast_b.calls[0].prompt)
        self.assertEqual([m["content"] for m in fast_b.calls[0].context_messages], ["Baseline turn", "Prompt A"])
        self.assertLess(run_a["context_snapshot"]["cutoff_rowid"], run_b["context_snapshot"]["cutoff_rowid"])

        # Run C started AFTER both complete deterministically sees all completed turns.
        run_c = orch.dispatch_prompt(
            conversation_id=conv["id"],
            prompt="Prompt C",
            targets=["fast_b"],
            expected_context_fingerprint=self._fp(orch, conv["id"]),
            wait=True,
        )
        contents_c = [m["content"] for m in fast_b.calls[1].context_messages]
        self.assertIn("Baseline turn", contents_c)
        self.assertIn("Prompt A", contents_c)
        self.assertIn("Prompt B", contents_c)
        self.assertIn("FAST_RESULT_FROM_B", contents_c)
        self.assertIn("LATE_RESULT_FROM_A", contents_c)
        self.assertEqual(run_c["context_snapshot"]["included_count"], 5)

    def test_stale_preview_race_and_empty_conversation_binding(self) -> None:
        alpha = TestOnlyFakeAdapter("alpha", "Alpha [TEST-ONLY]", response_text="OK")
        orch = NexusOrchestrator(
            store=self.store,
            registry=AdapterRegistry([alpha]),
            policy=ExecutionPolicy(allow_test_adapters=True),
        )
        conv = self.store.create_conversation("Empty conversation race")

        # Brand-new empty conversation exposes deterministic empty snapshot + fingerprint.
        empty_preview = orch.preview_context(conv["id"])
        self.assertEqual(empty_preview["included_count"], 0)
        self.assertEqual(empty_preview["transmitted_context_text"], "")
        self.assertTrue(len(empty_preview["context_fingerprint"]) == 64)

        # Simulate concurrent completion arriving AFTER empty preview was captured.
        self.store.add_message(
            conversation_id=conv["id"],
            role="assistant",
            sender_id="alpha",
            sender_name="Alpha [TEST-ONLY]",
            content="UNSEEN_CONCURRENT_TEXT",
            status="completed",
        )
        msgs_before = len(self.store.list_messages(conv["id"]))
        runs_before = len(self.store.list_runs(conv["id"]))
        events_before = len(self.store.list_events(conv["id"]))

        # Submission with stale empty fingerprint must fail closed with zero writes or provider calls.
        with self.assertRaises(StaleContextError) as ctx:
            orch.dispatch_prompt(
                conversation_id=conv["id"],
                prompt="Draft prompt",
                targets=["alpha"],
                expected_context_fingerprint=empty_preview["context_fingerprint"],
                wait=True,
            )
        self.assertEqual(len(alpha.calls), 0)
        self.assertEqual(len(self.store.list_messages(conv["id"])), msgs_before)
        self.assertEqual(len(self.store.list_runs(conv["id"])), runs_before)
        self.assertEqual(len(self.store.list_events(conv["id"])), events_before)

        # Resending with the refreshed fingerprint succeeds and transmits exact previewed text.
        refreshed = ctx.exception.current_snapshot
        self.assertIn("UNSEEN_CONCURRENT_TEXT", refreshed["transmitted_context_text"])
        out = orch.dispatch_prompt(
            conversation_id=conv["id"],
            prompt="Draft prompt",
            targets=["alpha"],
            expected_context_fingerprint=refreshed["context_fingerprint"],
            wait=True,
        )
        self.assertEqual(out["run"]["status"], "completed")
        self.assertEqual(len(alpha.calls), 1)
        self.assertEqual(
            alpha.calls[0].prompt,
            f"{refreshed['transmitted_context_text']}\n\n[CURRENT USER PROMPT]\nDraft prompt",
        )

    def test_per_agent_assignments_concurrent_isolated_and_switching_targets(self) -> None:
        barrier = threading.Barrier(4, timeout=3.0)
        agy = TestOnlyFakeAdapter("antigravity", "Antigravity [TEST-ONLY]", aliases=("agy",), barrier=barrier, response_text="AGY_DONE")
        gem = TestOnlyFakeAdapter("gemini", "Gemini [TEST-ONLY]", barrier=barrier, response_text="GEM_DONE")
        cla = TestOnlyFakeAdapter("claude", "Claude [TEST-ONLY]", barrier=barrier, response_text="CLA_DONE")
        cod = TestOnlyFakeAdapter("codex", "Codex [TEST-ONLY]", barrier=barrier, response_text="COD_DONE")
        orch = NexusOrchestrator(
            store=self.store,
            registry=AdapterRegistry([agy, gem, cla, cod]),
            policy=ExecutionPolicy(allow_test_adapters=True),
        )
        conv = self.store.create_conversation("Multi-task same chat")

        # Turn 1: distinct tasks to 4 agents concurrently with Barrier(4).
        tasks = {
            "antigravity": "TASK_ALPHA_UNIQUE",
            "gemini": "TASK_BETA_UNIQUE",
            "claude": "TASK_GAMMA_UNIQUE",
            "codex": "TASK_DELTA_UNIQUE",
        }
        preview = orch.preview_assignments(conv["id"], tasks)
        self.assertEqual(preview["targets"], ["antigravity", "claude", "codex", "gemini"])
        self.assertIn("may appear in later shared context", preview["shared_context_disclosure"])

        out1 = orch.dispatch_assignments(
            conversation_id=conv["id"],
            assignments=tasks,
            expected_context_fingerprint=preview["context_fingerprint"],
            expected_assignment_fingerprint=preview["assignment_fingerprint"],
            wait=True,
        )
        self.assertEqual(out1["run"]["status"], "completed")
        self.assertEqual(out1["run"]["kind"], "assignments")
        self.assertEqual(len(self.store.list_conversations()), 1)

        # Verify byte-for-byte outgoing match AND strict zero cross-leak of sibling new assignments.
        by_target = {item["provider_id"]: item for item in preview["per_target"]}
        adapters_by_id = {"antigravity": agy, "gemini": gem, "claude": cla, "codex": cod}
        for pid, adapter in adapters_by_id.items():
            self.assertEqual(len(adapter.calls), 1)
            sent = adapter.calls[0].prompt
            self.assertEqual(sent, by_target[pid]["outgoing_prompt"])
            self.assertIn(tasks[pid], sent)
            for other_pid, other_task in tasks.items():
                if other_pid != pid:
                    self.assertNotIn(other_task, sent)

        # Verify attribution metadata on trigger message and every reply.
        snap = self.store.get_conversation_snapshot(conv["id"])
        assert snap is not None
        trigger = snap["messages"][0]
        self.assertEqual(trigger["metadata"]["dispatch_mode"], "assignments")
        self.assertEqual(trigger["metadata"]["assignment_fingerprint"], preview["assignment_fingerprint"])
        replies = [m for m in snap["messages"] if m["role"] == "assistant"]
        self.assertEqual(len(replies), 4)
        for reply in replies:
            self.assertEqual(reply["parent_message_id"], trigger["id"])
            self.assertEqual(reply["metadata"]["dispatch_mode"], "assignments")
            self.assertEqual(
                reply["metadata"]["assignment_prompt_sha256"],
                sha256_text(tasks[reply["sender_id"]]),
            )

        # Turn 2: switch targets to ONLY {gemini, codex} in the SAME conversation!
        # Remove barriers so 2-agent call runs independently.
        gem.barrier = None
        cod.barrier = None
        tasks2 = {
            "gemini": "TURN2_GEM_ONLY",
            "codex": "TURN2_COD_ONLY",
        }
        preview2 = orch.preview_assignments(conv["id"], tasks2)
        self.assertEqual(preview2["targets"], ["codex", "gemini"])
        # Shared prior context discloses completed Turn 1 assignments & replies.
        self.assertIn("TASK_ALPHA_UNIQUE", preview2["context_preview"]["transmitted_context_text"])
        self.assertIn("AGY_DONE", preview2["context_preview"]["transmitted_context_text"])

        out2 = orch.dispatch_assignments(
            conversation_id=conv["id"],
            assignments=tasks2,
            expected_context_fingerprint=preview2["context_fingerprint"],
            expected_assignment_fingerprint=preview2["assignment_fingerprint"],
            wait=True,
        )
        self.assertEqual(out2["run"]["status"], "completed")
        self.assertEqual(len(self.store.list_conversations()), 1)
        # No cross-leak between Turn 2's NEW assignments!
        self.assertIn("TURN2_GEM_ONLY", gem.calls[1].prompt)
        self.assertNotIn("TURN2_COD_ONLY", gem.calls[1].prompt)
        self.assertIn("TURN2_COD_ONLY", cod.calls[1].prompt)
        self.assertNotIn("TURN2_GEM_ONLY", cod.calls[1].prompt)
        # Non-targeted agents were NOT invoked on Turn 2.
        self.assertEqual(len(agy.calls), 1)
        self.assertEqual(len(cla.calls), 1)

    def test_assignment_validation_and_stale_preview_races(self) -> None:
        agy = TestOnlyFakeAdapter("antigravity", "Antigravity [TEST-ONLY]", aliases=("agy",), response_text="OK")
        gem = TestOnlyFakeAdapter("gemini", "Gemini [TEST-ONLY]", response_text="OK")
        orch = NexusOrchestrator(
            store=self.store,
            registry=AdapterRegistry([agy, gem]),
            policy=ExecutionPolicy(allow_test_adapters=True),
        )
        conv = self.store.create_conversation("Validation & stale assignment")

        # Invalid/empty assignments rejected.
        for bad in (
            {},
            {"antigravity": "   "},
            {"unknown": "task"},
            {"antigravity": "A", "agy": "B"},
            {"antigravity": 123},  # type: ignore[dict-item]
        ):
            with self.assertRaises(DispatchError):
                orch.preview_assignments(conv["id"], bad)

        # Valid preview, then mutate assignment text -> stale assignment error, zero writes/calls.
        tasks = {"antigravity": "Original task", "gemini": "Other task"}
        preview = orch.preview_assignments(conv["id"], tasks)
        with self.assertRaises(StaleAssignmentError) as asg_ctx:
            orch.dispatch_assignments(
                conversation_id=conv["id"],
                assignments={"antigravity": "Tampered task", "gemini": "Other task"},
                expected_context_fingerprint=preview["context_fingerprint"],
                expected_assignment_fingerprint=preview["assignment_fingerprint"],
                wait=True,
            )
        self.assertEqual(asg_ctx.exception.reason, "assignments_or_targets_changed")
        self.assertEqual(len(agy.calls), 0)
        self.assertEqual(len(self.store.list_messages(conv["id"])), 0)
        self.assertEqual(len(self.store.list_runs(conv["id"])), 0)

        # Mutate conversation history -> stale context error, zero writes/calls.
        self.store.add_message(
            conversation_id=conv["id"],
            role="assistant",
            sender_id="gemini",
            sender_name="Gemini [TEST-ONLY]",
            content="CONCURRENT_ARRIVAL",
            status="completed",
        )
        msgs_before = len(self.store.list_messages(conv["id"]))
        runs_before = len(self.store.list_runs(conv["id"]))
        with self.assertRaises(StaleAssignmentError) as ctx_err:
            orch.dispatch_assignments(
                conversation_id=conv["id"],
                assignments=tasks,
                expected_context_fingerprint=preview["context_fingerprint"],
                expected_assignment_fingerprint=preview["assignment_fingerprint"],
                wait=True,
            )
        self.assertEqual(ctx_err.exception.reason, "context_and_assignments_changed")
        self.assertEqual(len(agy.calls), 0)
        self.assertEqual(len(self.store.list_messages(conv["id"])), msgs_before)
        self.assertEqual(len(self.store.list_runs(conv["id"])), runs_before)

        # Deliberate resend with refreshed preview succeeds.
        refreshed = ctx_err.exception.current_preview
        out = orch.dispatch_assignments(
            conversation_id=conv["id"],
            assignments=tasks,
            expected_context_fingerprint=refreshed["context_fingerprint"],
            expected_assignment_fingerprint=refreshed["assignment_fingerprint"],
            wait=True,
        )
        self.assertEqual(out["run"]["status"], "completed")
        self.assertEqual(len(agy.calls), 1)
        self.assertIn("CONCURRENT_ARRIVAL", agy.calls[0].prompt)
        self.assertIn("Original task", agy.calls[0].prompt)
        self.assertNotIn("Other task", agy.calls[0].prompt)


if __name__ == "__main__":
    unittest.main()
