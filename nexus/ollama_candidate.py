"""Offline Ollama contract. This module has no executable or transport interface."""

from __future__ import annotations

import hashlib
import hmac
import json
import re

from .adapters import ProviderAdapter
from .models import (
    COST_UNKNOWN,
    OLLAMA_CANDIDATE_BLOCK_REASON,
    ProviderInfo,
    ProviderRequest,
    ProviderResponse,
    STATUS_DISABLED_POLICY,
)

MODEL = "qwen3:4b"
MAX_PROMPT_BYTES = 12_000
MAX_RESPONSE_BYTES = 32_768
MAX_ANSWER_BYTES = 8_192
MAX_GENERATED_TOKENS = 256
MAX_TIMEOUT_SECONDS = 60

_DIGEST = re.compile(r"[0-9a-f]{64}")
_REASONING_TAG = re.compile(r"<\s*/?\s*think\b", re.IGNORECASE)
_METRIC_FIELDS = frozenset({
    "total_duration", "load_duration", "prompt_eval_count", "prompt_eval_duration",
    "eval_count", "eval_duration",
})
_RESPONSE_FIELDS = _METRIC_FIELDS | {
    "model", "created_at", "response", "done", "done_reason", "thinking",
}


class OllamaContractError(ValueError):
    """A fixed diagnostic that can be stored without leaking input or output."""


def encode_assignment(request: ProviderRequest) -> tuple[bytes, float]:
    """Build the proposed Generate body from the orchestrator's verified assignment."""
    fingerprint = request.metadata.get("assignment_fingerprint")
    outgoing_digest = request.metadata.get("outgoing_prompt_sha256")
    if (
        request.kind != "assignments"
        or not isinstance(fingerprint, str) or not _DIGEST.fullmatch(fingerprint)
        or not isinstance(outgoing_digest, str) or not _DIGEST.fullmatch(outgoing_digest)
    ):
        raise OllamaContractError("A verified exact assignment preview is required.")
    if not request.prompt or len(request.prompt) > MAX_PROMPT_BYTES:
        raise OllamaContractError("The exact assignment is empty or exceeds the input limit.")
    try:
        prompt = request.prompt.encode("utf-8")
    except UnicodeError:
        raise OllamaContractError("The exact assignment is not valid UTF-8.") from None
    if len(prompt) > MAX_PROMPT_BYTES:
        raise OllamaContractError("The exact assignment is empty or exceeds the input limit.")
    if not hmac.compare_digest(hashlib.sha256(prompt).hexdigest(), outgoing_digest):
        raise OllamaContractError("The outgoing assignment digest does not match.")
    if not 0 < request.timeout_seconds <= 300:
        raise OllamaContractError("The inference timeout is invalid.")

    body = json.dumps(
        {
            "model": MODEL,
            "prompt": request.prompt,
            "raw": True,
            "stream": False,
            "options": {"num_predict": MAX_GENERATED_TOKENS},
        },
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return body, min(request.timeout_seconds, MAX_TIMEOUT_SECONDS)


def _unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate JSON field")
        result[key] = value
    return result


def decode_answer(body: bytes) -> str:
    """Validate a bounded synthetic response. A future reader must cap bytes before buffering."""
    if not body or len(body) > MAX_RESPONSE_BYTES:
        raise OllamaContractError("The response envelope is empty or exceeds the byte limit.")
    try:
        data = json.loads(body.decode("utf-8"), object_pairs_hook=_unique_fields)
    except (ValueError, RecursionError):
        raise OllamaContractError("The response envelope is invalid.") from None
    if (
        not isinstance(data, dict)
        or data.keys() - _RESPONSE_FIELDS
        or data.get("model") != MODEL
        or data.get("done") is not True
        or data.get("done_reason") != "stop"
        or data.get("thinking", "") != ""
        or ("created_at" in data and not isinstance(data["created_at"], str))
        or any(type(data[key]) is not int or data[key] < 0 for key in data.keys() & _METRIC_FIELDS)
        or data.get("eval_count", 0) > MAX_GENERATED_TOKENS
    ):
        raise OllamaContractError("The response is incomplete or does not match the offline envelope contract.")
    answer = data.get("response")
    if not isinstance(answer, str) or not answer.strip() or _REASONING_TAG.search(answer):
        raise OllamaContractError("The response does not contain an unambiguous final answer.")
    try:
        answer_size = len(answer.encode("utf-8"))
    except UnicodeError:
        raise OllamaContractError("The final answer is not valid UTF-8.") from None
    if answer_size > MAX_ANSWER_BYTES:
        raise OllamaContractError("The final answer exceeds the byte limit.")
    return answer


class OllamaCandidateAdapter(ProviderAdapter):
    """Inert production candidate, intentionally absent from the default registry."""

    provider_id = "ollama-local"
    display_name = "Ollama qwen3:4b (blocked candidate)"

    def probe(self) -> ProviderInfo:
        return ProviderInfo(
            id=self.provider_id,
            display_name=self.display_name,
            integration_kind="ollama_candidate",
            integration_summary=OLLAMA_CANDIDATE_BLOCK_REASON,
            documented_command=None,
            binary_name=None,
            binary_path=None,
            availability="unverified",
            cost_policy=COST_UNKNOWN,
            cost_note="Cost and isolation have not been verified.",
            auth_verified=False,
            auth_note="No runtime or account was contacted.",
            supports_headless=False,
            supports_json_output=False,
            readiness={"ready": False, "live_invocation_allowed": False, "summary": OLLAMA_CANDIDATE_BLOCK_REASON},
        )

    def invoke(self, request: ProviderRequest) -> ProviderResponse:
        return ProviderResponse(
            provider_id=self.provider_id,
            status=STATUS_DISABLED_POLICY,
            error_code="ollama_live_hard_disabled",
            error_message=OLLAMA_CANDIDATE_BLOCK_REASON,
            latency_ms=0,
        )
