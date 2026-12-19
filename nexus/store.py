"""Durable local SQLite storage for NEXUS conversations, messages, runs, and events."""

from __future__ import annotations

import hmac
import json
import os
from pathlib import Path
import sqlite3
import threading
from typing import Any

from .models import (
    CONTEXT_ELIGIBLE_ROLES,
    CONTEXT_TRUNCATION_MARKER,
    DEFAULT_MAX_CONTEXT_CHARS,
    DEFAULT_MAX_CONTEXT_MESSAGES,
    DEFAULT_MAX_CONTEXT_MESSAGE_CHARS,
    SHARED_ASSIGNMENT_CONTEXT_DISCLOSURE,
    STATUS_COMPLETED,
    build_assignment_preview,
    compute_context_fingerprint,
    format_assignment_display_content,
    format_prior_context_block,
    new_id,
    sha256_text,
    summarize_context_snapshot,
    utc_now_iso,
)


class StaleContextError(Exception):
    """Raised when a submitted context preview fingerprint no longer matches current history."""

    def __init__(self, expected_fingerprint: str, current_snapshot: dict[str, Any]) -> None:
        self.expected_fingerprint = expected_fingerprint
        self.current_snapshot = current_snapshot
        super().__init__(
            "Conversation context changed since the preview was loaded. "
            "Review the refreshed context before resending."
        )


class StaleAssignmentError(Exception):
    """Raised when submitted targets, assignments, or context snapshot no longer match preview."""

    def __init__(
        self,
        *,
        expected_context_fingerprint: str,
        expected_assignment_fingerprint: str,
        current_preview: dict[str, Any],
        reason: str,
    ) -> None:
        self.expected_context_fingerprint = expected_context_fingerprint
        self.expected_assignment_fingerprint = expected_assignment_fingerprint
        self.current_preview = current_preview
        self.reason = reason
        super().__init__(
            f"Assignment preview is stale ({reason}). "
            "No message was saved and no provider was called. Review the refreshed exact "
            "per-target preview before resending."
        )

SCHEMA_SQL = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS conversations (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    metadata_json TEXT NOT NULL DEFAULT '{}'
);

CREATE TABLE IF NOT EXISTS messages (
    id TEXT PRIMARY KEY,
    conversation_id TEXT NOT NULL,
    role TEXT NOT NULL,
    sender_id TEXT NOT NULL,
    sender_name TEXT NOT NULL,
    content TEXT NOT NULL,
    status TEXT NOT NULL,
    targets_json TEXT NOT NULL DEFAULT '[]',
    parent_message_id TEXT,
    provenance_json TEXT,
    metadata_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    FOREIGN KEY (conversation_id) REFERENCES conversations(id) ON DELETE CASCADE,
    FOREIGN KEY (parent_message_id) REFERENCES messages(id) ON DELETE SET NULL
);

CREATE INDEX IF NOT EXISTS idx_messages_conversation_created
    ON messages(conversation_id, created_at, id);

CREATE TABLE IF NOT EXISTS dispatch_runs (
    id TEXT PRIMARY KEY,
    conversation_id TEXT NOT NULL,
    trigger_message_id TEXT NOT NULL,
    kind TEXT NOT NULL,
    requested_targets_json TEXT NOT NULL,
    status TEXT NOT NULL,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    FOREIGN KEY (conversation_id) REFERENCES conversations(id) ON DELETE CASCADE,
    FOREIGN KEY (trigger_message_id) REFERENCES messages(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_runs_conversation_started
    ON dispatch_runs(conversation_id, started_at);

CREATE TABLE IF NOT EXISTS dispatch_results (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    conversation_id TEXT NOT NULL,
    provider_id TEXT NOT NULL,
    provider_name TEXT NOT NULL,
    status TEXT NOT NULL,
    response_message_id TEXT,
    model TEXT,
    error_code TEXT,
    error_message TEXT,
    latency_ms INTEGER,
    cost_policy TEXT NOT NULL,
    cost_note TEXT,
    raw_metadata_json TEXT NOT NULL DEFAULT '{}',
    started_at TEXT NOT NULL,
    finished_at TEXT,
    FOREIGN KEY (run_id) REFERENCES dispatch_runs(id) ON DELETE CASCADE,
    FOREIGN KEY (conversation_id) REFERENCES conversations(id) ON DELETE CASCADE,
    FOREIGN KEY (response_message_id) REFERENCES messages(id) ON DELETE SET NULL
);

CREATE INDEX IF NOT EXISTS idx_results_run
    ON dispatch_results(run_id, provider_id);

CREATE TABLE IF NOT EXISTS events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id TEXT,
    run_id TEXT,
    event_type TEXT NOT NULL,
    actor TEXT NOT NULL,
    payload_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    FOREIGN KEY (conversation_id) REFERENCES conversations(id) ON DELETE CASCADE
);

CREATE INDEX IF NOT EXISTS idx_events_conversation_id
    ON events(conversation_id, id);
"""


def _dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _loads(raw: str | None, fallback: Any) -> Any:
    if raw is None or raw == "":
        return fallback
    return json.loads(raw)


class NexusStore:
    """Thread-safe local SQLite store with durable WAL journaling and append-only events."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        if str(self.db_path) != ":memory:":
            self.db_path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            try:
                fd = os.open(self.db_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            except FileExistsError:
                pass  # Preserve existing database permissions.
            else:
                os.close(fd)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(
            str(self.db_path),
            check_same_thread=False,
            isolation_level=None,
        )
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode = WAL;")
            self._conn.execute("PRAGMA synchronous = FULL;")
            self._conn.execute("PRAGMA foreign_keys = ON;")
            self._conn.executescript(SCHEMA_SQL)

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _row_to_conversation(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "title": row["title"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
            "metadata": _loads(row["metadata_json"], {}),
        }

    def _row_to_message(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "conversation_id": row["conversation_id"],
            "role": row["role"],
            "sender_id": row["sender_id"],
            "sender_name": row["sender_name"],
            "content": row["content"],
            "status": row["status"],
            "targets": _loads(row["targets_json"], []),
            "parent_message_id": row["parent_message_id"],
            "provenance": _loads(row["provenance_json"], None),
            "metadata": _loads(row["metadata_json"], {}),
            "created_at": row["created_at"],
        }

    def _row_to_run(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "conversation_id": row["conversation_id"],
            "trigger_message_id": row["trigger_message_id"],
            "kind": row["kind"],
            "requested_targets": _loads(row["requested_targets_json"], []),
            "status": row["status"],
            "started_at": row["started_at"],
            "finished_at": row["finished_at"],
        }

    def _row_to_result(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "run_id": row["run_id"],
            "conversation_id": row["conversation_id"],
            "provider_id": row["provider_id"],
            "provider_name": row["provider_name"],
            "status": row["status"],
            "response_message_id": row["response_message_id"],
            "model": row["model"],
            "error_code": row["error_code"],
            "error_message": row["error_message"],
            "latency_ms": row["latency_ms"],
            "cost_policy": row["cost_policy"],
            "cost_note": row["cost_note"],
            "raw_metadata": _loads(row["raw_metadata_json"], {}),
            "started_at": row["started_at"],
            "finished_at": row["finished_at"],
        }

    def _row_to_event(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "conversation_id": row["conversation_id"],
            "run_id": row["run_id"],
            "event_type": row["event_type"],
            "actor": row["actor"],
            "payload": _loads(row["payload_json"], {}),
            "created_at": row["created_at"],
        }

    def _append_event_locked(
        self,
        *,
        event_type: str,
        actor: str,
        conversation_id: str | None = None,
        run_id: str | None = None,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        now = utc_now_iso()
        cur = self._conn.execute(
            """
            INSERT INTO events (conversation_id, run_id, event_type, actor, payload_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (conversation_id, run_id, event_type, actor, _dumps(payload or {}), now),
        )
        return {
            "id": cur.lastrowid,
            "conversation_id": conversation_id,
            "run_id": run_id,
            "event_type": event_type,
            "actor": actor,
            "payload": payload or {},
            "created_at": now,
        }

    def append_event(
        self,
        *,
        event_type: str,
        actor: str,
        conversation_id: str | None = None,
        run_id: str | None = None,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            return self._append_event_locked(
                event_type=event_type,
                actor=actor,
                conversation_id=conversation_id,
                run_id=run_id,
                payload=payload,
            )

    def create_conversation(
        self,
        title: str | None = None,
        metadata: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        clean_title = (title or "").strip() or "New NEXUS conversation"
        conv_id = new_id("conv")
        now = utc_now_iso()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute(
                    """
                    INSERT INTO conversations (id, title, created_at, updated_at, metadata_json)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (conv_id, clean_title, now, now, _dumps(metadata or {})),
                )
                self._append_event_locked(
                    event_type="conversation.created",
                    actor="user",
                    conversation_id=conv_id,
                    payload={"title": clean_title},
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        return {
            "id": conv_id,
            "title": clean_title,
            "created_at": now,
            "updated_at": now,
            "metadata": metadata or {},
        }

    def list_conversations(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT c.*,
                       (SELECT COUNT(*) FROM messages m WHERE m.conversation_id = c.id) AS message_count
                FROM conversations c
                ORDER BY c.updated_at DESC, c.created_at DESC
                """
            ).fetchall()
        items = []
        for row in rows:
            item = self._row_to_conversation(row)
            item["message_count"] = row["message_count"]
            items.append(item)
        return items

    def get_conversation(self, conversation_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM conversations WHERE id = ?",
                (conversation_id,),
            ).fetchone()
        return self._row_to_conversation(row) if row else None

    def rename_conversation(self, conversation_id: str, title: str) -> dict[str, Any] | None:
        clean_title = title.strip()
        if not clean_title:
            raise ValueError("Conversation title must not be empty.")
        now = utc_now_iso()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                cur = self._conn.execute(
                    "UPDATE conversations SET title = ?, updated_at = ? WHERE id = ?",
                    (clean_title, now, conversation_id),
                )
                if cur.rowcount == 0:
                    self._conn.execute("ROLLBACK")
                    return None
                self._append_event_locked(
                    event_type="conversation.renamed",
                    actor="user",
                    conversation_id=conversation_id,
                    payload={"title": clean_title},
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        return self.get_conversation(conversation_id)

    def delete_conversation(self, conversation_id: str) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM conversations WHERE id = ?",
                (conversation_id,),
            )
            return cur.rowcount > 0

    def add_message(
        self,
        *,
        conversation_id: str,
        role: str,
        sender_id: str,
        sender_name: str,
        content: str,
        status: str = "completed",
        targets: list[str] | None = None,
        parent_message_id: str | None = None,
        provenance: dict[str, Any] | None = None,
        metadata: dict[str, Any] | None = None,
        event_type: str | None = None,
        run_id: str | None = None,
        event_payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        msg_id = new_id("msg")
        now = utc_now_iso()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute(
                    """
                    INSERT INTO messages (
                        id, conversation_id, role, sender_id, sender_name, content,
                        status, targets_json, parent_message_id, provenance_json,
                        metadata_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        msg_id,
                        conversation_id,
                        role,
                        sender_id,
                        sender_name,
                        content,
                        status,
                        _dumps(targets or []),
                        parent_message_id,
                        _dumps(provenance) if provenance is not None else None,
                        _dumps(metadata or {}),
                        now,
                    ),
                )
                self._conn.execute(
                    "UPDATE conversations SET updated_at = ? WHERE id = ?",
                    (now, conversation_id),
                )
                if event_type:
                    payload = dict(event_payload or {})
                    payload.setdefault("message_id", msg_id)
                    payload.setdefault("role", role)
                    payload.setdefault("sender_id", sender_id)
                    payload.setdefault("status", status)
                    self._append_event_locked(
                        event_type=event_type,
                        actor=sender_id,
                        conversation_id=conversation_id,
                        run_id=run_id,
                        payload=payload,
                    )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        return {
            "id": msg_id,
            "conversation_id": conversation_id,
            "role": role,
            "sender_id": sender_id,
            "sender_name": sender_name,
            "content": content,
            "status": status,
            "targets": targets or [],
            "parent_message_id": parent_message_id,
            "provenance": provenance,
            "metadata": metadata or {},
            "created_at": now,
        }

    def get_message(self, message_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM messages WHERE id = ?",
                (message_id,),
            ).fetchone()
        return self._row_to_message(row) if row else None

    def list_messages(self, conversation_id: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM messages
                WHERE conversation_id = ?
                ORDER BY rowid ASC
                """,
                (conversation_id,),
            ).fetchall()
        return [self._row_to_message(row) for row in rows]

    def create_dispatch_run(
        self,
        *,
        conversation_id: str,
        trigger_message_id: str,
        kind: str,
        requested_targets: list[str],
    ) -> dict[str, Any]:
        run_id = new_id("run")
        now = utc_now_iso()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute(
                    """
                    INSERT INTO dispatch_runs (
                        id, conversation_id, trigger_message_id, kind,
                        requested_targets_json, status, started_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        run_id,
                        conversation_id,
                        trigger_message_id,
                        kind,
                        _dumps(requested_targets),
                        "running",
                        now,
                    ),
                )
                self._append_event_locked(
                    event_type="dispatch.started",
                    actor="nexus",
                    conversation_id=conversation_id,
                    run_id=run_id,
                    payload={
                        "kind": kind,
                        "trigger_message_id": trigger_message_id,
                        "targets": requested_targets,
                        "target_count": len(requested_targets),
                    },
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        return {
            "id": run_id,
            "conversation_id": conversation_id,
            "trigger_message_id": trigger_message_id,
            "kind": kind,
            "requested_targets": requested_targets,
            "status": "running",
            "started_at": now,
            "finished_at": None,
        }

    def record_dispatch_result(
        self,
        *,
        run_id: str,
        conversation_id: str,
        provider_id: str,
        provider_name: str,
        status: str,
        response_message_id: str | None,
        model: str | None,
        error_code: str | None,
        error_message: str | None,
        latency_ms: int | None,
        cost_policy: str,
        cost_note: str | None,
        raw_metadata: dict[str, Any] | None,
        started_at: str,
    ) -> dict[str, Any]:
        result_id = new_id("res")
        finished_at = utc_now_iso()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute(
                    """
                    INSERT INTO dispatch_results (
                        id, run_id, conversation_id, provider_id, provider_name,
                        status, response_message_id, model, error_code, error_message,
                        latency_ms, cost_policy, cost_note, raw_metadata_json,
                        started_at, finished_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        result_id,
                        run_id,
                        conversation_id,
                        provider_id,
                        provider_name,
                        status,
                        response_message_id,
                        model,
                        error_code,
                        error_message,
                        latency_ms,
                        cost_policy,
                        cost_note,
                        _dumps(raw_metadata or {}),
                        started_at,
                        finished_at,
                    ),
                )
                self._append_event_locked(
                    event_type=f"provider.{status}",
                    actor=provider_id,
                    conversation_id=conversation_id,
                    run_id=run_id,
                    payload={
                        "result_id": result_id,
                        "provider_id": provider_id,
                        "provider_name": provider_name,
                        "status": status,
                        "response_message_id": response_message_id,
                        "model": model,
                        "error_code": error_code,
                        "error_message": error_message,
                        "latency_ms": latency_ms,
                        "cost_policy": cost_policy,
                    },
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise
        return {
            "id": result_id,
            "run_id": run_id,
            "conversation_id": conversation_id,
            "provider_id": provider_id,
            "provider_name": provider_name,
            "status": status,
            "response_message_id": response_message_id,
            "model": model,
            "error_code": error_code,
            "error_message": error_message,
            "latency_ms": latency_ms,
            "cost_policy": cost_policy,
            "cost_note": cost_note,
            "raw_metadata": raw_metadata or {},
            "started_at": started_at,
            "finished_at": finished_at,
        }

    def finish_dispatch_run(self, run_id: str, conversation_id: str, status: str, summary: dict[str, Any]) -> None:
        now = utc_now_iso()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute(
                    "UPDATE dispatch_runs SET status = ?, finished_at = ? WHERE id = ?",
                    (status, now, run_id),
                )
                self._conn.execute(
                    "UPDATE conversations SET updated_at = ? WHERE id = ?",
                    (now, conversation_id),
                )
                self._append_event_locked(
                    event_type="dispatch.finished",
                    actor="nexus",
                    conversation_id=conversation_id,
                    run_id=run_id,
                    payload={"status": status, **summary},
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

    def list_runs(self, conversation_id: str) -> list[dict[str, Any]]:
        with self._lock:
            run_rows = self._conn.execute(
                """
                SELECT * FROM dispatch_runs
                WHERE conversation_id = ?
                ORDER BY rowid ASC
                """,
                (conversation_id,),
            ).fetchall()
            res_rows = self._conn.execute(
                """
                SELECT * FROM dispatch_results
                WHERE conversation_id = ?
                ORDER BY rowid ASC
                """,
                (conversation_id,),
            ).fetchall()
        results_by_run: dict[str, list[dict[str, Any]]] = {}
        for rrow in res_rows:
            res = self._row_to_result(rrow)
            results_by_run.setdefault(res["run_id"], []).append(res)
        runs = []
        for row in run_rows:
            run = self._row_to_run(row)
            run["results"] = results_by_run.get(run["id"], [])
            runs.append(run)
        return runs

    def list_events(self, conversation_id: str, after_id: int = 0, limit: int = 200) -> list[dict[str, Any]]:
        safe_limit = max(1, min(int(limit), 1000))
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM events
                WHERE conversation_id = ? AND id > ?
                ORDER BY id ASC
                LIMIT ?
                """,
                (conversation_id, max(0, int(after_id)), safe_limit),
            ).fetchall()
        return [self._row_to_event(row) for row in rows]

    def _build_context_snapshot_locked(
        self,
        conversation_id: str,
        *,
        max_messages: int = DEFAULT_MAX_CONTEXT_MESSAGES,
        max_chars: int = DEFAULT_MAX_CONTEXT_CHARS,
        max_message_chars: int = DEFAULT_MAX_CONTEXT_MESSAGE_CHARS,
        cutoff_rowid: int | None = None,
    ) -> dict[str, Any]:
        safe_max_messages = max(0, int(max_messages))
        safe_max_chars = max(0, int(max_chars))
        safe_max_msg_chars = max(1, int(max_message_chars))

        if cutoff_rowid is None:
            cutoff_row = self._conn.execute(
                "SELECT COALESCE(MAX(rowid), 0) AS cutoff FROM messages WHERE conversation_id = ?",
                (conversation_id,),
            ).fetchone()
            effective_cutoff = int(cutoff_row["cutoff"]) if cutoff_row else 0
        else:
            effective_cutoff = int(cutoff_rowid)

        rows = self._conn.execute(
            """
            SELECT rowid, * FROM messages
            WHERE conversation_id = ? AND rowid <= ?
            ORDER BY rowid ASC
            """,
            (conversation_id, effective_cutoff),
        ).fetchall()

        eligible: list[sqlite3.Row] = []
        excluded_by_status: dict[str, int] = {}
        for row in rows:
            role = row["role"]
            status = row["status"]
            if role not in CONTEXT_ELIGIBLE_ROLES:
                key = f"role:{role}"
                excluded_by_status[key] = excluded_by_status.get(key, 0) + 1
                continue
            if status != STATUS_COMPLETED:
                excluded_by_status[status] = excluded_by_status.get(status, 0) + 1
                continue
            eligible.append(row)

        packed_rev: list[dict[str, Any]] = []
        total_chars = 0
        if safe_max_messages > 0 and safe_max_chars > 0:
            for row in reversed(eligible):
                if len(packed_rev) >= safe_max_messages:
                    break
                remaining = safe_max_chars - total_chars
                if remaining <= 0:
                    break
                raw_content = str(row["content"] or "")
                original_len = len(raw_content)
                content_hash = sha256_text(raw_content)

                # Apply per-message cap first.
                truncated = False
                candidate = raw_content
                if len(candidate) > safe_max_msg_chars:
                    marker_len = len(CONTEXT_TRUNCATION_MARKER)
                    slice_len = max(0, safe_max_msg_chars - marker_len)
                    candidate = raw_content[:slice_len] + CONTEXT_TRUNCATION_MARKER
                    if len(candidate) > safe_max_msg_chars:
                        candidate = candidate[:safe_max_msg_chars]
                    truncated = True

                # Enforce total snapshot character cap deterministically without skipping middle turns.
                if len(candidate) > remaining:
                    if not packed_rev:
                        marker_len = len(CONTEXT_TRUNCATION_MARKER)
                        if remaining > marker_len:
                            candidate = raw_content[: remaining - marker_len] + CONTEXT_TRUNCATION_MARKER
                        else:
                            candidate = raw_content[:remaining]
                        truncated = True
                    else:
                        break

                prov = _loads(row["provenance_json"], None)
                entry: dict[str, Any] = {
                    "id": row["id"],
                    "rowid": int(row["rowid"]),
                    "role": row["role"],
                    "sender_id": row["sender_id"],
                    "sender_name": row["sender_name"],
                    "status": row["status"],
                    "created_at": row["created_at"],
                    "content": candidate,
                    "original_chars": original_len,
                    "included_chars": len(candidate),
                    "truncated": truncated,
                    "content_sha256": content_hash,
                }
                if isinstance(prov, dict) and prov.get("source_message_id"):
                    entry["handoff_source_message_id"] = prov.get("source_message_id")
                    entry["handoff_source_provider_name"] = prov.get("source_provider_name")

                packed_rev.append(entry)
                total_chars += len(candidate)

        included = list(reversed(packed_rev))
        omitted_for_bounds = len(eligible) - len(included)
        snapshot: dict[str, Any] = {
            "conversation_id": conversation_id,
            "cutoff_rowid": effective_cutoff,
            "max_messages": safe_max_messages,
            "max_chars": safe_max_chars,
            "max_message_chars": safe_max_msg_chars,
            "included_count": len(included),
            "omitted_for_bounds": omitted_for_bounds,
            "excluded_count": sum(excluded_by_status.values()),
            "excluded_by_status": excluded_by_status,
            "total_chars": total_chars,
            "included_messages": included,
        }
        transmitted_text = format_prior_context_block(snapshot)
        snapshot["transmitted_context_text"] = transmitted_text
        snapshot["context_fingerprint"] = compute_context_fingerprint(snapshot, transmitted_text)
        return snapshot

    def capture_context_snapshot(
        self,
        conversation_id: str,
        *,
        max_messages: int = DEFAULT_MAX_CONTEXT_MESSAGES,
        max_chars: int = DEFAULT_MAX_CONTEXT_CHARS,
        max_message_chars: int = DEFAULT_MAX_CONTEXT_MESSAGE_CHARS,
        cutoff_rowid: int | None = None,
    ) -> dict[str, Any]:
        """Capture a bounded, deterministic snapshot of prior completed conversation messages."""
        with self._lock:
            return self._build_context_snapshot_locked(
                conversation_id,
                max_messages=max_messages,
                max_chars=max_chars,
                max_message_chars=max_message_chars,
                cutoff_rowid=cutoff_rowid,
            )

    def begin_prompt_dispatch(
        self,
        *,
        conversation_id: str,
        prompt: str,
        targets: list[str],
        expected_context_fingerprint: str,
        max_context_messages: int = DEFAULT_MAX_CONTEXT_MESSAGES,
        max_context_chars: int = DEFAULT_MAX_CONTEXT_CHARS,
        max_context_message_chars: int = DEFAULT_MAX_CONTEXT_MESSAGE_CHARS,
    ) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        """Atomically verify context fingerprint, snapshot prior context, persist prompt, and create run."""
        expected_fp = (expected_context_fingerprint or "").strip()
        if not expected_fp:
            raise ValueError("expected_context_fingerprint is required for normal prompt dispatch.")

        msg_id = new_id("msg")
        run_id = new_id("run")
        now = utc_now_iso()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                conv_row = self._conn.execute(
                    "SELECT * FROM conversations WHERE id = ?",
                    (conversation_id,),
                ).fetchone()
                if conv_row is None:
                    raise KeyError(f"Conversation '{conversation_id}' not found.")

                snapshot = self._build_context_snapshot_locked(
                    conversation_id,
                    max_messages=max_context_messages,
                    max_chars=max_context_chars,
                    max_message_chars=max_context_message_chars,
                )
                if not hmac.compare_digest(
                    snapshot["context_fingerprint"].encode("utf-8"),
                    expected_fp.encode("utf-8"),
                ):
                    raise StaleContextError(expected_fp, snapshot)

                ctx_summary = summarize_context_snapshot(snapshot)
                msg_meta = {"context_snapshot": ctx_summary}

                self._conn.execute(
                    """
                    INSERT INTO messages (
                        id, conversation_id, role, sender_id, sender_name, content,
                        status, targets_json, parent_message_id, provenance_json,
                        metadata_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        msg_id,
                        conversation_id,
                        "user",
                        "user",
                        "You",
                        prompt,
                        STATUS_COMPLETED,
                        _dumps(targets),
                        None,
                        None,
                        _dumps(msg_meta),
                        now,
                    ),
                )

                if conv_row["title"] == "New NEXUS conversation":
                    snippet = prompt.replace("\n", " ").strip()[:60]
                    if len(prompt) > 60:
                        snippet += "…"
                    self._conn.execute(
                        "UPDATE conversations SET title = ?, updated_at = ? WHERE id = ?",
                        (snippet, now, conversation_id),
                    )
                    self._append_event_locked(
                        event_type="conversation.renamed",
                        actor="user",
                        conversation_id=conversation_id,
                        payload={"title": snippet},
                    )
                else:
                    self._conn.execute(
                        "UPDATE conversations SET updated_at = ? WHERE id = ?",
                        (now, conversation_id),
                    )

                self._append_event_locked(
                    event_type="message.user",
                    actor="user",
                    conversation_id=conversation_id,
                    payload={
                        "message_id": msg_id,
                        "role": "user",
                        "sender_id": "user",
                        "status": STATUS_COMPLETED,
                        "targets": targets,
                        "target_count": len(targets),
                        "context_included_count": ctx_summary["included_count"],
                        "context_cutoff_rowid": ctx_summary["cutoff_rowid"],
                    },
                )

                self._conn.execute(
                    """
                    INSERT INTO dispatch_runs (
                        id, conversation_id, trigger_message_id, kind,
                        requested_targets_json, status, started_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        run_id,
                        conversation_id,
                        msg_id,
                        "prompt",
                        _dumps(targets),
                        "running",
                        now,
                    ),
                )
                self._append_event_locked(
                    event_type="dispatch.started",
                    actor="nexus",
                    conversation_id=conversation_id,
                    run_id=run_id,
                    payload={
                        "kind": "prompt",
                        "trigger_message_id": msg_id,
                        "targets": targets,
                        "target_count": len(targets),
                        "context_snapshot": ctx_summary,
                    },
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

        user_msg = {
            "id": msg_id,
            "conversation_id": conversation_id,
            "role": "user",
            "sender_id": "user",
            "sender_name": "You",
            "content": prompt,
            "status": STATUS_COMPLETED,
            "targets": targets,
            "parent_message_id": None,
            "provenance": None,
            "metadata": msg_meta,
            "created_at": now,
        }
        run = {
            "id": run_id,
            "conversation_id": conversation_id,
            "trigger_message_id": msg_id,
            "kind": "prompt",
            "requested_targets": targets,
            "status": "running",
            "started_at": now,
            "finished_at": None,
        }
        return user_msg, run, snapshot

    def begin_assignment_dispatch(
        self,
        *,
        conversation_id: str,
        assignments_ordered: list[tuple[str, str, str]],
        expected_context_fingerprint: str,
        expected_assignment_fingerprint: str,
        max_context_messages: int = DEFAULT_MAX_CONTEXT_MESSAGES,
        max_context_chars: int = DEFAULT_MAX_CONTEXT_CHARS,
        max_context_message_chars: int = DEFAULT_MAX_CONTEXT_MESSAGE_CHARS,
    ) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        """Atomically verify context + assignment fingerprints, persist trigger message, and create run."""
        expected_ctx_fp = (expected_context_fingerprint or "").strip()
        expected_asg_fp = (expected_assignment_fingerprint or "").strip()
        if not expected_ctx_fp:
            raise ValueError("expected_context_fingerprint is required for assignment dispatch.")
        if not expected_asg_fp:
            raise ValueError("expected_assignment_fingerprint is required for assignment dispatch.")
        if not assignments_ordered:
            raise ValueError("At least one target assignment is required.")

        msg_id = new_id("msg")
        run_id = new_id("run")
        now = utc_now_iso()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                conv_row = self._conn.execute(
                    "SELECT * FROM conversations WHERE id = ?",
                    (conversation_id,),
                ).fetchone()
                if conv_row is None:
                    raise KeyError(f"Conversation '{conversation_id}' not found.")

                snapshot = self._build_context_snapshot_locked(
                    conversation_id,
                    max_messages=max_context_messages,
                    max_chars=max_context_chars,
                    max_message_chars=max_context_message_chars,
                )
                preview = build_assignment_preview(snapshot, assignments_ordered)
                ctx_match = hmac.compare_digest(
                    preview["context_fingerprint"].encode("utf-8"),
                    expected_ctx_fp.encode("utf-8"),
                )
                asg_match = hmac.compare_digest(
                    preview["assignment_fingerprint"].encode("utf-8"),
                    expected_asg_fp.encode("utf-8"),
                )
                if not ctx_match or not asg_match:
                    if not ctx_match and not asg_match:
                        reason = "context_and_assignments_changed"
                    elif not ctx_match:
                        reason = "context_changed"
                    else:
                        reason = "assignments_or_targets_changed"
                    raise StaleAssignmentError(
                        expected_context_fingerprint=expected_ctx_fp,
                        expected_assignment_fingerprint=expected_asg_fp,
                        current_preview=preview,
                        reason=reason,
                    )

                targets = preview["targets"]
                per_target = preview["per_target"]
                display_content = format_assignment_display_content(per_target)
                ctx_summary = summarize_context_snapshot(snapshot)
                msg_meta = {
                    "dispatch_mode": "assignments",
                    "assignment_fingerprint": preview["assignment_fingerprint"],
                    "context_snapshot": ctx_summary,
                    "shared_context_disclosure": SHARED_ASSIGNMENT_CONTEXT_DISCLOSURE,
                    "assignments": [
                        {
                            "provider_id": item["provider_id"],
                            "provider_name": item["provider_name"],
                            "assignment_text": item["assignment_text"],
                            "assignment_sha256": item["assignment_sha256"],
                            "outgoing_sha256": item["outgoing_sha256"],
                            "outgoing_chars": item["outgoing_chars"],
                        }
                        for item in per_target
                    ],
                }

                self._conn.execute(
                    """
                    INSERT INTO messages (
                        id, conversation_id, role, sender_id, sender_name, content,
                        status, targets_json, parent_message_id, provenance_json,
                        metadata_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        msg_id,
                        conversation_id,
                        "user",
                        "user",
                        "You (Assignments)",
                        display_content,
                        STATUS_COMPLETED,
                        _dumps(targets),
                        None,
                        None,
                        _dumps(msg_meta),
                        now,
                    ),
                )

                if conv_row["title"] == "New NEXUS conversation":
                    names = ", ".join(item["provider_name"] for item in per_target)
                    snippet = f"Assignments ({len(per_target)}): {names}"[:60]
                    self._conn.execute(
                        "UPDATE conversations SET title = ?, updated_at = ? WHERE id = ?",
                        (snippet, now, conversation_id),
                    )
                    self._append_event_locked(
                        event_type="conversation.renamed",
                        actor="user",
                        conversation_id=conversation_id,
                        payload={"title": snippet},
                    )
                else:
                    self._conn.execute(
                        "UPDATE conversations SET updated_at = ? WHERE id = ?",
                        (now, conversation_id),
                    )

                self._append_event_locked(
                    event_type="message.user",
                    actor="user",
                    conversation_id=conversation_id,
                    payload={
                        "message_id": msg_id,
                        "role": "user",
                        "sender_id": "user",
                        "dispatch_mode": "assignments",
                        "status": STATUS_COMPLETED,
                        "targets": targets,
                        "target_count": len(targets),
                        "assignment_fingerprint": preview["assignment_fingerprint"],
                        "context_included_count": ctx_summary["included_count"],
                        "context_cutoff_rowid": ctx_summary["cutoff_rowid"],
                    },
                )

                self._conn.execute(
                    """
                    INSERT INTO dispatch_runs (
                        id, conversation_id, trigger_message_id, kind,
                        requested_targets_json, status, started_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        run_id,
                        conversation_id,
                        msg_id,
                        "assignments",
                        _dumps(targets),
                        "running",
                        now,
                    ),
                )
                self._append_event_locked(
                    event_type="dispatch.started",
                    actor="nexus",
                    conversation_id=conversation_id,
                    run_id=run_id,
                    payload={
                        "kind": "assignments",
                        "trigger_message_id": msg_id,
                        "targets": targets,
                        "target_count": len(targets),
                        "assignment_fingerprint": preview["assignment_fingerprint"],
                        "assignment_hashes": {
                            item["provider_id"]: {
                                "assignment_sha256": item["assignment_sha256"],
                                "outgoing_sha256": item["outgoing_sha256"],
                            }
                            for item in per_target
                        },
                        "context_snapshot": ctx_summary,
                    },
                )
                self._conn.execute("COMMIT")
            except Exception:
                self._conn.execute("ROLLBACK")
                raise

        user_msg = {
            "id": msg_id,
            "conversation_id": conversation_id,
            "role": "user",
            "sender_id": "user",
            "sender_name": "You (Assignments)",
            "content": display_content,
            "status": STATUS_COMPLETED,
            "targets": targets,
            "parent_message_id": None,
            "provenance": None,
            "metadata": msg_meta,
            "created_at": now,
        }
        run = {
            "id": run_id,
            "conversation_id": conversation_id,
            "trigger_message_id": msg_id,
            "kind": "assignments",
            "requested_targets": targets,
            "status": "running",
            "started_at": now,
            "finished_at": None,
        }
        return user_msg, run, preview

    def get_conversation_snapshot(self, conversation_id: str) -> dict[str, Any] | None:
        conv = self.get_conversation(conversation_id)
        if conv is None:
            return None
        messages = self.list_messages(conversation_id)
        runs = self.list_runs(conversation_id)
        events = self.list_events(conversation_id, after_id=0, limit=500)
        return {
            "conversation": conv,
            "messages": messages,
            "runs": runs,
            "events": events,
            "last_event_id": events[-1]["id"] if events else 0,
        }
