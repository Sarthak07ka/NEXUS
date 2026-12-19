"""Unit tests for durable local SQLite conversation and event history."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest

from nexus.models import default_db_path
from nexus.store import NexusStore, StaleContextError


class StoreTests(unittest.TestCase):
    def test_durability_across_reopen_and_event_ordering(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "nexus.db"
            store = NexusStore(db_path)
            conv = store.create_conversation("Architecture review")
            user_msg = store.add_message(
                conversation_id=conv["id"],
                role="user",
                sender_id="user",
                sender_name="You",
                content="Compare options",
                targets=["antigravity", "claude", "gemini"],
                event_type="message.user",
            )
            run = store.create_dispatch_run(
                conversation_id=conv["id"],
                trigger_message_id=user_msg["id"],
                kind="prompt",
                requested_targets=["antigravity", "claude", "gemini"],
            )
            resp_msg = store.add_message(
                conversation_id=conv["id"],
                role="assistant",
                sender_id="claude",
                sender_name="Claude",
                content="Option A is simpler.",
                parent_message_id=user_msg["id"],
            )
            store.record_dispatch_result(
                run_id=run["id"],
                conversation_id=conv["id"],
                provider_id="claude",
                provider_name="Claude",
                status="completed",
                response_message_id=resp_msg["id"],
                model="test-model",
                error_code=None,
                error_message=None,
                latency_ms=42,
                cost_policy="test_only",
                cost_note="synthetic",
                raw_metadata={"ok": True},
                started_at=run["started_at"],
            )
            store.finish_dispatch_run(run["id"], conv["id"], "completed", {"completed_count": 1})
            store.close()

            # Reopen fresh instance from disk to verify durable persistence.
            reopened = NexusStore(db_path)
            try:
                snap = reopened.get_conversation_snapshot(conv["id"])
                self.assertIsNotNone(snap)
                assert snap is not None
                self.assertEqual(snap["conversation"]["title"], "Architecture review")
                self.assertEqual(len(snap["messages"]), 2)
                self.assertEqual(snap["messages"][0]["targets"], ["antigravity", "claude", "gemini"])
                self.assertEqual(len(snap["runs"]), 1)
                self.assertEqual(snap["runs"][0]["status"], "completed")
                self.assertEqual(len(snap["runs"][0]["results"]), 1)
                event_types = [e["event_type"] for e in snap["events"]]
                self.assertEqual(
                    event_types,
                    [
                        "conversation.created",
                        "message.user",
                        "dispatch.started",
                        "provider.completed",
                        "dispatch.finished",
                    ],
                )
                first_id = snap["events"][0]["id"]
                later = reopened.list_events(conv["id"], after_id=first_id)
                self.assertEqual(len(later), 4)
                self.assertTrue(all(e["id"] > first_id for e in later))
            finally:
                reopened.close()

    def test_rename_and_delete_cascade(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = NexusStore(Path(tmp) / "nexus.db")
            try:
                conv = store.create_conversation("Old title")
                store.add_message(
                    conversation_id=conv["id"],
                    role="user",
                    sender_id="user",
                    sender_name="You",
                    content="hi",
                )
                renamed = store.rename_conversation(conv["id"], "New title")
                self.assertIsNotNone(renamed)
                assert renamed is not None
                self.assertEqual(renamed["title"], "New title")
                self.assertTrue(store.delete_conversation(conv["id"]))
                self.assertIsNone(store.get_conversation(conv["id"]))
                self.assertEqual(store.list_messages(conv["id"]), [])
                self.assertEqual(store.list_events(conv["id"]), [])
            finally:
                store.close()

    def test_context_snapshot_cutoff_and_exclusions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = NexusStore(Path(tmp) / "nexus.db")
            try:
                conv = store.create_conversation("Context cutoff")
                m1 = store.add_message(
                    conversation_id=conv["id"], role="user", sender_id="user", sender_name="You", content="Turn 1"
                )
                store.add_message(
                    conversation_id=conv["id"],
                    role="assistant",
                    sender_id="claude",
                    sender_name="Claude",
                    content="Err output",
                    status="error",
                )
                store.add_message(
                    conversation_id=conv["id"],
                    role="assistant",
                    sender_id="gemini",
                    sender_name="Gemini",
                    content="Blocked output",
                    status="disabled_policy",
                )
                store.add_message(
                    conversation_id=conv["id"],
                    role="system",
                    sender_id="system",
                    sender_name="System",
                    content="Internal note",
                    status="completed",
                )
                m_ok = store.add_message(
                    conversation_id=conv["id"],
                    role="assistant",
                    sender_id="codex",
                    sender_name="Codex",
                    content="Completed reply",
                    status="completed",
                )
                snap_before_last = store.capture_context_snapshot(conv["id"], cutoff_rowid=3)
                self.assertEqual([m["id"] for m in snap_before_last["included_messages"]], [m1["id"]])
                self.assertEqual(snap_before_last["excluded_by_status"], {"error": 1, "disabled_policy": 1})

                snap_all = store.capture_context_snapshot(conv["id"])
                self.assertEqual([m["id"] for m in snap_all["included_messages"]], [m1["id"], m_ok["id"]])
                self.assertEqual(
                    snap_all["excluded_by_status"],
                    {"error": 1, "disabled_policy": 1, "role:system": 1},
                )
            finally:
                store.close()

    def test_default_db_path_macos_linux_xdg_and_fallback(self) -> None:
        fake_home = Path("/Users/example")
        self.assertEqual(
            default_db_path(platform="darwin", env={}, home=fake_home),
            fake_home / "Library" / "Application Support" / "NEXUS" / "nexus.db",
        )
        self.assertEqual(
            default_db_path(platform="linux", env={"XDG_DATA_HOME": "/custom/xdg"}, home=fake_home),
            Path("/custom/xdg") / "nexus" / "nexus.db",
        )
        self.assertEqual(
            default_db_path(platform="linux", env={}, home=fake_home),
            fake_home / ".local" / "share" / "nexus" / "nexus.db",
        )
        # Relative XDG_DATA_HOME must be ignored per XDG Base Directory Specification.
        self.assertEqual(
            default_db_path(platform="linux", env={"XDG_DATA_HOME": "relative/dir"}, home=fake_home),
            fake_home / ".local" / "share" / "nexus" / "nexus.db",
        )

    def test_begin_prompt_dispatch_rejects_stale_fingerprint_atomically(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = NexusStore(Path(tmp) / "nexus.db")
            try:
                conv = store.create_conversation("Atomic stale check")
                stale_preview = store.capture_context_snapshot(conv["id"])
                store.add_message(
                    conversation_id=conv["id"],
                    role="assistant",
                    sender_id="claude",
                    sender_name="Claude",
                    content="Concurrent completion",
                    status="completed",
                )
                msg_count_before = len(store.list_messages(conv["id"]))
                run_count_before = len(store.list_runs(conv["id"]))
                event_count_before = len(store.list_events(conv["id"]))

                with self.assertRaises(StaleContextError) as ctx:
                    store.begin_prompt_dispatch(
                        conversation_id=conv["id"],
                        prompt="Should NOT be saved",
                        targets=["claude"],
                        expected_context_fingerprint=stale_preview["context_fingerprint"],
                    )

                self.assertEqual(len(store.list_messages(conv["id"])), msg_count_before)
                self.assertEqual(len(store.list_runs(conv["id"])), run_count_before)
                self.assertEqual(len(store.list_events(conv["id"])), event_count_before)
                self.assertEqual(ctx.exception.current_snapshot["included_count"], 1)
                self.assertIn("Concurrent completion", ctx.exception.current_snapshot["transmitted_context_text"])
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
