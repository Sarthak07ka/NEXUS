"""Concurrent multi-provider orchestration engine with policy gating and handoffs."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
import re
import threading
import time
from typing import Any

from .adapters import AdapterRegistry
from .models import (
    APPLE_LOCAL_ID,
    ASSIGNMENT_REQUIRED,
    AVAILABILITY_LOCAL_UNAVAILABLE,
    AVAILABILITY_MISSING_CLI,
    AVAILABILITY_UNSUPPORTED,
    ExecutionPolicy,
    ProviderInfo,
    ProviderRequest,
    ProviderResponse,
    STATUS_COMPLETED,
    STATUS_DISABLED_POLICY,
    STATUS_ERROR,
    STATUS_UNAVAILABLE,
    STATUS_UNSUPPORTED,
    build_assignment_preview,
    build_provenance,
    format_context_prompt,
    format_handoff_prompt,
    new_id,
    summarize_context_snapshot,
    utc_now_iso,
)
from .store import NexusStore, StaleAssignmentError, StaleContextError

MENTION_RE = re.compile(r"(?:^|[\s(\[{])@([a-zA-Z0-9][a-zA-Z0-9_-]*)")


class DispatchError(ValueError):
    """Raised when a dispatch or handoff request has invalid input."""


class NexusOrchestrator:
    """Dispatches prompts and targeted handoffs to any number of providers concurrently."""

    def __init__(
        self,
        *,
        store: NexusStore,
        registry: AdapterRegistry,
        policy: ExecutionPolicy | None = None,
    ) -> None:
        self.store = store
        self.registry = registry
        self.policy = policy or ExecutionPolicy()
        self._active_threads_lock = threading.Lock()
        self._active_threads: set[threading.Thread] = set()

    def list_providers(self) -> list[dict[str, Any]]:
        """Return honest local provider status enriched with current server policy evaluation."""
        items: list[dict[str, Any]] = []
        for info in self.registry.probe_all():
            allowed, block_code, block_reason = self.policy.evaluate(info)
            data = info.to_dict()
            data["execution_enabled"] = allowed
            data["block_code"] = block_code
            data["block_reason"] = block_reason
            items.append(data)
        return items

    def parse_mentions(self, text: str) -> list[str]:
        """Extract recognized provider IDs from `@mention` tokens in prompt text."""
        found: list[str] = []
        seen: set[str] = set()
        for match in MENTION_RE.finditer(text):
            resolved = self.registry.resolve_id(match.group(1))
            if resolved and resolved not in seen:
                seen.add(resolved)
                found.append(resolved)
        return found

    def resolve_targets(self, explicit_targets: list[str] | None, prompt_text: str = "") -> list[str]:
        """Resolve and deduplicate explicit targets plus `@mentions` (no two-agent limit)."""
        resolved: list[str] = []
        unknown: list[str] = []
        seen: set[str] = set()

        for raw in explicit_targets or []:
            if not isinstance(raw, str) or not raw.strip():
                continue
            pid = self.registry.resolve_id(raw)
            if pid is None:
                unknown.append(raw)
                continue
            if pid not in seen:
                seen.add(pid)
                resolved.append(pid)

        if unknown:
            raise DispatchError(f"Unknown provider target(s): {', '.join(unknown)}")

        for pid in self.parse_mentions(prompt_text):
            if pid not in seen:
                seen.add(pid)
                resolved.append(pid)

        if not resolved:
            raise DispatchError("Select at least one provider target or include an @mention.")

        return resolved

    def preview_context(self, conversation_id: str) -> dict[str, Any]:
        """Return the deterministic prior-completed context snapshot for the next prompt."""
        if self.store.get_conversation(conversation_id) is None:
            raise DispatchError(f"Conversation '{conversation_id}' not found.")
        return self.store.capture_context_snapshot(
            conversation_id,
            max_messages=self.policy.max_context_messages,
            max_chars=self.policy.max_context_chars,
            max_message_chars=self.policy.max_context_message_chars,
        )

    def normalize_assignments(self, assignments: dict[str, str] | None) -> list[tuple[str, str, str]]:
        """Validate, resolve aliases, and deterministically order per-agent assignments."""
        if not isinstance(assignments, dict) or not assignments:
            raise DispatchError("Provide at least one target with a non-empty assignment.")

        normalized_by_pid: dict[str, tuple[str, str]] = {}
        unknown: list[str] = []
        empty_targets: list[str] = []
        duplicates: list[str] = []

        for raw_target, raw_text in assignments.items():
            if not isinstance(raw_target, str) or not raw_target.strip():
                raise DispatchError("Assignment target keys must be non-empty strings.")
            pid = self.registry.resolve_id(raw_target)
            if pid is None:
                unknown.append(raw_target)
                continue
            if pid in normalized_by_pid:
                duplicates.append(raw_target)
                continue
            if not isinstance(raw_text, str):
                raise DispatchError(f"Assignment for '{raw_target}' must be a string.")
            clean_text = raw_text.strip()
            if not clean_text:
                empty_targets.append(pid)
                continue
            adapter = self.registry.get(pid)
            display_name = adapter.display_name if adapter else pid
            normalized_by_pid[pid] = (display_name, clean_text)

        if unknown:
            raise DispatchError(f"Unknown provider target(s): {', '.join(unknown)}")
        if duplicates:
            raise DispatchError(f"Duplicate provider alias target(s): {', '.join(duplicates)}")
        if empty_targets:
            raise DispatchError(
                f"Assignment task must not be empty for: {', '.join(sorted(empty_targets))}"
            )
        if not normalized_by_pid:
            raise DispatchError("Provide at least one target with a non-empty assignment.")

        return [
            (pid, normalized_by_pid[pid][0], normalized_by_pid[pid][1])
            for pid in sorted(normalized_by_pid.keys())
        ]

    def preview_assignments(
        self,
        conversation_id: str,
        assignments: dict[str, str] | None,
    ) -> dict[str, Any]:
        """Return exact per-target outgoing payloads and binding fingerprints without writing."""
        if self.store.get_conversation(conversation_id) is None:
            raise DispatchError(f"Conversation '{conversation_id}' not found.")
        ordered = self.normalize_assignments(assignments)
        snapshot = self.store.capture_context_snapshot(
            conversation_id,
            max_messages=self.policy.max_context_messages,
            max_chars=self.policy.max_context_chars,
            max_message_chars=self.policy.max_context_message_chars,
        )
        return build_assignment_preview(snapshot, ordered)

    def _build_blocked_status(self, info: ProviderInfo, block_code: str | None) -> str:
        if info.availability == AVAILABILITY_UNSUPPORTED or block_code == "integration_unsupported":
            return STATUS_UNSUPPORTED
        if info.availability in (AVAILABILITY_MISSING_CLI, AVAILABILITY_LOCAL_UNAVAILABLE) or block_code == "cli_missing":
            return STATUS_UNAVAILABLE
        return STATUS_DISABLED_POLICY

    def _run_single_provider(
        self,
        *,
        conversation_id: str,
        run_id: str,
        trigger_message_id: str,
        provider_id: str,
        prompt_text: str,
        kind: str,
        provenance: dict[str, Any] | None,
        context_messages: list[dict[str, Any]] | None,
        request_metadata: dict[str, Any] | None,
        timeout_seconds: float,
    ) -> dict[str, Any]:
        adapter = self.registry.get(provider_id)
        if adapter is None:
            raise RuntimeError(f"Adapter vanished for provider '{provider_id}'")

        info = adapter.probe()
        started_at = utc_now_iso()
        allowed, block_code, block_reason = self.policy.evaluate(info)

        if not allowed:
            status = self._build_blocked_status(info, block_code)
            response = ProviderResponse(
                provider_id=info.id,
                status=status,
                content="",
                error_code=block_code,
                error_message=block_reason,
                latency_ms=0,
                cost_note=info.cost_note,
                raw_metadata={
                    "availability": info.availability,
                    "cost_policy": info.cost_policy,
                    "auth_verified": info.auth_verified,
                    "is_test_only": info.is_test_only,
                },
            )
        else:
            is_local = info.id == APPLE_LOCAL_ID
            metadata = dict(request_metadata or {})
            if is_local:
                metadata = {
                    key: metadata[key]
                    for key in ("assignment_fingerprint", "outgoing_prompt_sha256")
                    if key in metadata
                }
            request = ProviderRequest(
                request_id=new_id("req"),
                conversation_id=conversation_id,
                run_id=run_id,
                prompt=prompt_text,
                timeout_seconds=timeout_seconds,
                kind=kind,
                provenance=None if is_local else provenance,
                context_messages=[] if is_local else list(context_messages or []),
                metadata=metadata,
            )
            t0 = time.monotonic()
            try:
                response = adapter.invoke(request)
            except Exception as exc:  # Isolate adapter faults from sibling providers.
                elapsed_ms = int((time.monotonic() - t0) * 1000)
                response = ProviderResponse(
                    provider_id=info.id,
                    status=STATUS_ERROR,
                    content="",
                    error_code="adapter_exception",
                    error_message=(
                        "The Apple on-device adapter raised an unexpected error."
                        if is_local else f"{info.display_name} adapter raised an unexpected error: {exc}"
                    ),
                    latency_ms=elapsed_ms,
                    cost_note=info.cost_note,
                )

        # Persist clearly attributed assistant message (or attributed error/status card).
        msg_content = response.content if response.status == STATUS_COMPLETED else (response.error_message or response.content or f"Status: {response.status}")
        msg_metadata: dict[str, Any] = {
            "run_id": run_id,
            "provider_id": info.id,
            "provider_name": info.display_name,
            "model": response.model,
            "latency_ms": response.latency_ms,
            "cost_policy": info.cost_policy,
            "cost_note": response.cost_note or info.cost_note,
            "error_code": response.error_code,
            "error_message": response.error_message,
            "availability": info.availability,
            "auth_verified": info.auth_verified,
            "is_test_only": info.is_test_only,
            "raw_metadata": response.raw_metadata,
        }
        if kind == "handoff" and provenance is not None:
            msg_metadata["handoff_source_message_id"] = provenance.get("source_message_id")
            msg_metadata["handoff_source_provider_name"] = provenance.get("source_provider_name")
        if kind == "assignments" and request_metadata:
            msg_metadata["dispatch_mode"] = "assignments"
            for key in ("assignment_fingerprint", "assignment_prompt_sha256", "outgoing_prompt_sha256"):
                if key in request_metadata:
                    msg_metadata[key] = request_metadata[key]

        resp_msg = self.store.add_message(
            conversation_id=conversation_id,
            role="assistant",
            sender_id=info.id,
            sender_name=info.display_name,
            content=msg_content,
            status=response.status,
            targets=[],
            parent_message_id=trigger_message_id,
            provenance=provenance if kind == "handoff" else None,
            metadata=msg_metadata,
        )

        result = self.store.record_dispatch_result(
            run_id=run_id,
            conversation_id=conversation_id,
            provider_id=info.id,
            provider_name=info.display_name,
            status=response.status,
            response_message_id=resp_msg["id"],
            model=response.model,
            error_code=response.error_code,
            error_message=response.error_message,
            latency_ms=response.latency_ms,
            cost_policy=info.cost_policy,
            cost_note=response.cost_note or info.cost_note,
            raw_metadata=response.raw_metadata,
            started_at=started_at,
        )
        return result

    def _execute_run(
        self,
        *,
        conversation_id: str,
        run_id: str,
        trigger_message_id: str,
        targets: list[str],
        prompt_text: str,
        kind: str,
        provenance: dict[str, Any] | None,
        context_messages: list[dict[str, Any]] | None,
        request_metadata: dict[str, Any] | None,
        per_target_prompts: dict[str, str] | None,
        per_target_metadata: dict[str, dict[str, Any]] | None,
        timeout_seconds: float,
    ) -> list[dict[str, Any]]:
        worker_count = max(1, min(len(targets), self.policy.max_concurrent_workers))
        results: list[dict[str, Any]] = []
        with ThreadPoolExecutor(max_workers=worker_count, thread_name_prefix=f"nexus-{run_id}") as pool:
            future_map = {
                pool.submit(
                    self._run_single_provider,
                    conversation_id=conversation_id,
                    run_id=run_id,
                    trigger_message_id=trigger_message_id,
                    provider_id=pid,
                    prompt_text=(per_target_prompts[pid] if per_target_prompts and pid in per_target_prompts else prompt_text),
                    kind=kind,
                    provenance=provenance,
                    context_messages=context_messages,
                    request_metadata=(per_target_metadata[pid] if per_target_metadata and pid in per_target_metadata else request_metadata),
                    timeout_seconds=timeout_seconds,
                ): pid
                for pid in targets
            }
            for future in as_completed(future_map):
                results.append(future.result())

        completed_count = sum(1 for r in results if r["status"] == STATUS_COMPLETED)
        total_count = len(results)
        if completed_count == total_count and total_count > 0:
            run_status = "completed"
        elif completed_count > 0:
            run_status = "partial"
        else:
            run_status = "failed"

        counts_by_status: dict[str, int] = {}
        for r in results:
            counts_by_status[r["status"]] = counts_by_status.get(r["status"], 0) + 1

        self.store.finish_dispatch_run(
            run_id,
            conversation_id,
            run_status,
            {
                "target_count": total_count,
                "completed_count": completed_count,
                "counts_by_status": counts_by_status,
            },
        )
        return results

    def _start_run(
        self,
        *,
        conversation_id: str,
        trigger_message_id: str,
        targets: list[str],
        prompt_text: str,
        kind: str,
        provenance: dict[str, Any] | None,
        context_messages: list[dict[str, Any]] | None = None,
        request_metadata: dict[str, Any] | None = None,
        per_target_prompts: dict[str, str] | None = None,
        per_target_metadata: dict[str, dict[str, Any]] | None = None,
        existing_run: dict[str, Any] | None = None,
        timeout_seconds: float | None,
        wait: bool,
    ) -> tuple[dict[str, Any], list[dict[str, Any]] | None]:
        effective_timeout = float(
            self.policy.default_timeout_seconds if timeout_seconds is None else timeout_seconds
        )
        if not 0 < effective_timeout <= 300:
            raise DispatchError("timeout_seconds must be between 0 and 300.")

        run = existing_run or self.store.create_dispatch_run(
            conversation_id=conversation_id,
            trigger_message_id=trigger_message_id,
            kind=kind,
            requested_targets=targets,
        )

        if wait:
            results = self._execute_run(
                conversation_id=conversation_id,
                run_id=run["id"],
                trigger_message_id=trigger_message_id,
                targets=targets,
                prompt_text=prompt_text,
                kind=kind,
                provenance=provenance,
                context_messages=context_messages,
                request_metadata=request_metadata,
                per_target_prompts=per_target_prompts,
                per_target_metadata=per_target_metadata,
                timeout_seconds=effective_timeout,
            )
            updated_runs = [r for r in self.store.list_runs(conversation_id) if r["id"] == run["id"]]
            return (updated_runs[0] if updated_runs else run), results

        def _bg() -> None:
            try:
                self._execute_run(
                    conversation_id=conversation_id,
                    run_id=run["id"],
                    trigger_message_id=trigger_message_id,
                    targets=targets,
                    prompt_text=prompt_text,
                    kind=kind,
                    provenance=provenance,
                    context_messages=context_messages,
                    request_metadata=request_metadata,
                    per_target_prompts=per_target_prompts,
                    per_target_metadata=per_target_metadata,
                    timeout_seconds=effective_timeout,
                )
            finally:
                with self._active_threads_lock:
                    self._active_threads.discard(threading.current_thread())

        t = threading.Thread(target=_bg, name=f"nexus-coord-{run['id']}", daemon=True)
        with self._active_threads_lock:
            self._active_threads.add(t)
        t.start()
        return run, None

    def wait_for_idle(self, timeout: float = 10.0) -> None:
        """Wait for any in-flight background dispatch coordinator threads to finish."""
        deadline = time.monotonic() + timeout
        while True:
            with self._active_threads_lock:
                threads = list(self._active_threads)
            if not threads:
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            for t in threads:
                t.join(timeout=max(0.01, remaining))

    def dispatch_prompt(
        self,
        *,
        conversation_id: str,
        prompt: str,
        targets: list[str] | None = None,
        expected_context_fingerprint: str | None = None,
        timeout_seconds: float | None = None,
        wait: bool = False,
    ) -> dict[str, Any]:
        """Store a user prompt and dispatch concurrently after atomically verifying preview fingerprint."""
        clean_prompt = (prompt or "").strip()
        if not clean_prompt:
            raise DispatchError("Prompt must not be empty.")
        clean_fp = expected_context_fingerprint.strip() if isinstance(expected_context_fingerprint, str) else ""
        if not clean_fp:
            raise DispatchError("expected_context_fingerprint is required; refresh the context preview first.")
        resolved_targets = self.resolve_targets(targets, clean_prompt)
        if APPLE_LOCAL_ID in resolved_targets:
            raise DispatchError(ASSIGNMENT_REQUIRED)
        effective_timeout = float(
            self.policy.default_timeout_seconds if timeout_seconds is None else timeout_seconds
        )
        if not 0 < effective_timeout <= 300:
            raise DispatchError("timeout_seconds must be between 0 and 300.")

        try:
            user_msg, initial_run, context_snapshot = self.store.begin_prompt_dispatch(
                conversation_id=conversation_id,
                prompt=clean_prompt,
                targets=resolved_targets,
                expected_context_fingerprint=clean_fp,
                max_context_messages=self.policy.max_context_messages,
                max_context_chars=self.policy.max_context_chars,
                max_context_message_chars=self.policy.max_context_message_chars,
            )
        except KeyError as exc:
            raise DispatchError(str(exc)) from exc
        except ValueError as exc:
            raise DispatchError(str(exc)) from exc
        # StaleContextError propagates intentionally so API returns 409 Conflict without writing/running.

        ctx_summary = summarize_context_snapshot(context_snapshot)
        formatted_prompt = format_context_prompt(context_snapshot, clean_prompt)

        run, results = self._start_run(
            conversation_id=conversation_id,
            trigger_message_id=user_msg["id"],
            targets=resolved_targets,
            prompt_text=formatted_prompt,
            kind="prompt",
            provenance=None,
            context_messages=context_snapshot["included_messages"],
            request_metadata={"user_prompt": clean_prompt, "context_snapshot": ctx_summary},
            existing_run=initial_run,
            timeout_seconds=effective_timeout,
            wait=wait,
        )
        return {
            "message": user_msg,
            "run": run,
            "results": results,
            "targets": resolved_targets,
            "context_snapshot": ctx_summary,
        }

    def dispatch_assignments(
        self,
        *,
        conversation_id: str,
        assignments: dict[str, str] | None,
        expected_context_fingerprint: str | None,
        expected_assignment_fingerprint: str | None,
        timeout_seconds: float | None = None,
        wait: bool = False,
    ) -> dict[str, Any]:
        """Dispatch distinct per-agent tasks concurrently with zero cross-leak of new assignments."""
        ordered = self.normalize_assignments(assignments)
        clean_ctx_fp = expected_context_fingerprint.strip() if isinstance(expected_context_fingerprint, str) else ""
        clean_asg_fp = expected_assignment_fingerprint.strip() if isinstance(expected_assignment_fingerprint, str) else ""
        if not clean_ctx_fp:
            raise DispatchError("expected_context_fingerprint is required; preview assignments first.")
        if not clean_asg_fp:
            raise DispatchError("expected_assignment_fingerprint is required; preview assignments first.")

        effective_timeout = float(
            self.policy.default_timeout_seconds if timeout_seconds is None else timeout_seconds
        )
        if not 0 < effective_timeout <= 300:
            raise DispatchError("timeout_seconds must be between 0 and 300.")

        try:
            user_msg, initial_run, preview = self.store.begin_assignment_dispatch(
                conversation_id=conversation_id,
                assignments_ordered=ordered,
                expected_context_fingerprint=clean_ctx_fp,
                expected_assignment_fingerprint=clean_asg_fp,
                max_context_messages=self.policy.max_context_messages,
                max_context_chars=self.policy.max_context_chars,
                max_context_message_chars=self.policy.max_context_message_chars,
            )
        except KeyError as exc:
            raise DispatchError(str(exc)) from exc
        except ValueError as exc:
            raise DispatchError(str(exc)) from exc
        # StaleAssignmentError propagates intentionally so API returns 409 Conflict.

        context_snapshot = preview["context_preview"]
        ctx_summary = summarize_context_snapshot(context_snapshot)
        per_target_prompts = {
            item["provider_id"]: item["outgoing_prompt"]
            for item in preview["per_target"]
        }
        per_target_metadata = {
            item["provider_id"]: {
                "dispatch_mode": "assignments",
                "assignment_fingerprint": preview["assignment_fingerprint"],
                "assignment_prompt": item["assignment_text"],
                "assignment_prompt_sha256": item["assignment_sha256"],
                "outgoing_prompt_sha256": item["outgoing_sha256"],
                "context_snapshot": ctx_summary,
            }
            for item in preview["per_target"]
        }

        run, results = self._start_run(
            conversation_id=conversation_id,
            trigger_message_id=user_msg["id"],
            targets=preview["targets"],
            prompt_text="",
            kind="assignments",
            provenance=None,
            context_messages=context_snapshot["included_messages"],
            request_metadata=None,
            per_target_prompts=per_target_prompts,
            per_target_metadata=per_target_metadata,
            existing_run=initial_run,
            timeout_seconds=effective_timeout,
            wait=wait,
        )
        return {
            "message": user_msg,
            "run": run,
            "results": results,
            "targets": preview["targets"],
            "context_snapshot": ctx_summary,
            "assignment_fingerprint": preview["assignment_fingerprint"],
            "assignment_preview": preview,
        }

    def dispatch_handoff(
        self,
        *,
        conversation_id: str,
        source_message_id: str,
        targets: list[str],
        instruction: str = "",
        timeout_seconds: float | None = None,
        wait: bool = False,
    ) -> dict[str, Any]:
        """Create a provenance-tracked handoff from a message and dispatch to N targets."""
        if self.store.get_conversation(conversation_id) is None:
            raise DispatchError(f"Conversation '{conversation_id}' not found.")
        source_msg = self.store.get_message(source_message_id)
        if source_msg is None or source_msg["conversation_id"] != conversation_id:
            raise DispatchError(f"Source message '{source_message_id}' not found in conversation.")

        clean_instruction = (instruction or "").strip()
        resolved_targets = self.resolve_targets(targets, clean_instruction)
        if APPLE_LOCAL_ID in resolved_targets:
            raise DispatchError(ASSIGNMENT_REQUIRED)
        provenance = build_provenance(
            source_msg,
            user_instruction=clean_instruction,
            initiated_by="user",
        )
        envelope_prompt = format_handoff_prompt(source_msg, provenance)

        display_content = (
            clean_instruction
            if clean_instruction
            else f"Handed off message from {source_msg['sender_name']} ({source_msg['id']})."
        )
        handoff_msg = self.store.add_message(
            conversation_id=conversation_id,
            role="handoff",
            sender_id="user",
            sender_name="You (Handoff)",
            content=display_content,
            status=STATUS_COMPLETED,
            targets=resolved_targets,
            parent_message_id=source_msg["id"],
            provenance=provenance,
            metadata={"envelope_preview": envelope_prompt[:500]},
            event_type="handoff.created",
            event_payload={
                "source_message_id": source_msg["id"],
                "source_provider_id": source_msg["sender_id"],
                "source_provider_name": source_msg["sender_name"],
                "source_content_sha256": provenance["source_content_sha256"],
                "targets": resolved_targets,
                "target_count": len(resolved_targets),
                "chain_depth": provenance["chain_depth"],
            },
        )

        run, results = self._start_run(
            conversation_id=conversation_id,
            trigger_message_id=handoff_msg["id"],
            targets=resolved_targets,
            prompt_text=envelope_prompt,
            kind="handoff",
            provenance=provenance,
            timeout_seconds=timeout_seconds,
            wait=wait,
        )
        return {
            "message": handoff_msg,
            "run": run,
            "results": results,
            "targets": resolved_targets,
            "provenance": provenance,
        }
