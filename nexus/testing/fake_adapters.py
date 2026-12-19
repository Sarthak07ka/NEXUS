"""Explicitly TEST-ONLY fake provider adapters for verifying NEXUS orchestration.

These adapters are NEVER registered in the default NEXUS runtime server.
Every ProviderInfo and ProviderResponse marks is_test_only=True and clearly
labels responses as synthetic test output so they can never be mistaken for
real AI provider calls.
"""

from __future__ import annotations

import threading
import time
from typing import Any, Callable

from ..adapters import ProviderAdapter
from ..models import (
    AVAILABILITY_AVAILABLE,
    COST_TEST_ONLY,
    ProviderInfo,
    ProviderRequest,
    ProviderResponse,
    STATUS_COMPLETED,
    STATUS_ERROR,
    STATUS_TIMEOUT,
    build_provider_readiness,
)


class TestOnlyFakeAdapter(ProviderAdapter):
    """In-memory synthetic adapter for unit and integration testing only."""

    def __init__(
        self,
        provider_id: str,
        display_name: str | None = None,
        *,
        aliases: tuple[str, ...] = (),
        delay_seconds: float = 0.0,
        mode: str = "ok",  # "ok" | "error" | "timeout" | "exception"
        response_text: str | None = None,
        model: str = "test-fake-v1",
        barrier: threading.Barrier | None = None,
        on_invoke: Callable[[ProviderRequest], None] | None = None,
    ) -> None:
        self.provider_id = provider_id
        self.display_name = display_name or f"{provider_id.title()} [TEST-ONLY FAKE]"
        self.aliases = aliases
        self.delay_seconds = delay_seconds
        self.mode = mode
        self.response_text = response_text
        self.model = model
        self.barrier = barrier
        self.on_invoke = on_invoke
        self.calls: list[ProviderRequest] = []
        self._lock = threading.Lock()

    def probe(self) -> ProviderInfo:
        return ProviderInfo(
            id=self.provider_id,
            display_name=self.display_name,
            integration_kind="test_only_fake",
            integration_summary="EXPLICITLY TEST-ONLY synthetic fake adapter (no real provider calls).",
            documented_command=None,
            binary_name=None,
            binary_path=None,
            availability=AVAILABILITY_AVAILABLE,
            cost_policy=COST_TEST_ONLY,
            cost_note="Test-only in-memory fake adapter; makes zero external or paid calls.",
            auth_verified=False,
            auth_note="Test-only fake adapter; no authentication exists.",
            supports_headless=True,
            supports_json_output=True,
            limitations=["TEST-ONLY fake adapter; never enabled in production/default runtime."],
            is_test_only=True,
            readiness=build_provider_readiness(
                availability=AVAILABILITY_AVAILABLE,
                supports_headless=True,
                safety_profile="test_only",
                safety_note="Test-only in-memory fake adapter.",
                is_test_only=True,
            ),
        )

    def invoke(self, request: ProviderRequest) -> ProviderResponse:
        with self._lock:
            self.calls.append(request)
        if self.on_invoke is not None:
            self.on_invoke(request)

        t0 = time.monotonic()
        if self.barrier is not None:
            self.barrier.wait(timeout=max(1.0, request.timeout_seconds))

        if self.delay_seconds > 0:
            time.sleep(self.delay_seconds)

        elapsed_ms = int((time.monotonic() - t0) * 1000)

        if self.mode == "exception":
            raise RuntimeError(f"Simulated crash inside test-only adapter {self.provider_id}")
        if self.mode == "timeout":
            return ProviderResponse(
                provider_id=self.provider_id,
                status=STATUS_TIMEOUT,
                error_code="simulated_timeout",
                error_message=f"[TEST-ONLY] Simulated timeout for {self.display_name}",
                latency_ms=elapsed_ms,
                cost_note="Test-only synthetic timeout.",
            )
        if self.mode == "error":
            return ProviderResponse(
                provider_id=self.provider_id,
                status=STATUS_ERROR,
                error_code="simulated_error",
                error_message=f"[TEST-ONLY] Simulated error for {self.display_name}",
                latency_ms=elapsed_ms,
                cost_note="Test-only synthetic error.",
            )

        body = (
            self.response_text
            if self.response_text is not None
            else f"[TEST-ONLY FAKE RESPONSE from {self.provider_id}] Received {request.kind}: {request.prompt}"
        )
        raw_meta: dict[str, Any] = {
            "is_test_only": True,
            "request_id": request.request_id,
            "kind": request.kind,
        }
        return ProviderResponse(
            provider_id=self.provider_id,
            status=STATUS_COMPLETED,
            content=body,
            model=self.model,
            latency_ms=elapsed_ms,
            cost_note="Test-only in-memory fake adapter.",
            raw_metadata=raw_meta,
        )
