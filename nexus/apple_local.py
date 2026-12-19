"""Opt-in bridge to the bundled, single-purpose Swift on-device helper."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import os
from pathlib import Path
import platform
import subprocess
import sys
from tempfile import TemporaryDirectory
import threading
import time

from .adapters import ProviderAdapter
from .models import (
    APPLE_LOCAL_ID,
    ASSIGNMENT_REQUIRED,
    AVAILABILITY_AVAILABLE,
    AVAILABILITY_LOCAL_UNAVAILABLE,
    COST_FREE_VERIFIED,
    ProviderInfo,
    ProviderRequest,
    ProviderResponse,
    STATUS_COMPLETED,
    STATUS_DISABLED_POLICY,
    STATUS_ERROR,
    STATUS_TIMEOUT,
    STATUS_UNAVAILABLE,
    sha256_text,
)

MAX_INPUT_BYTES = 12_000
MAX_OUTPUT_BYTES = 8_192
MAX_TIMEOUT_SECONDS = 60
MODEL = "SystemLanguageModel.default"
COST_NOTE = "On-device inference uses no metered provider API or account."
SCOPE_NOTE = "A fresh text session receives only the exact assignment preview. No model tools or workspace context."
UNAVAILABLE = {
    69: "The on-device model is unavailable on this OS or device.",
    70: "The device is ineligible for the on-device model.",
    71: "Apple Intelligence is disabled.",
    72: "The on-device model is not ready.",
}


SWIFT_SOURCE = Path(__file__).resolve().parent / "swift" / "NexusAppleLocal.swift"
TOOLCHAIN = Path("/Library/Developer/CommandLineTools")
BUILD_TIMEOUT_SECONDS = 60


class AppleLocalBuildError(RuntimeError):
    """The opt-in local helper could not be built safely."""


@contextmanager
def build_apple_local_adapter() -> Iterator[ProviderAdapter]:
    """Build only the bundled source using the installed Apple Command Line Tools."""
    if sys.platform != "darwin" or platform.machine() != "arm64":
        raise AppleLocalBuildError("Apple on-device inference requires an Apple Silicon Mac.")
    tools = TOOLCHAIN / "usr/bin"
    compiler = tools / "swiftc"
    sdk = TOOLCHAIN / "SDKs" / "MacOSX.sdk"
    if not compiler.is_file() or not sdk.is_dir():
        raise AppleLocalBuildError("The installed Apple Command Line Tools and macOS SDK are required.")

    try:
        build = TemporaryDirectory(prefix="nexus-apple-local-", dir="/tmp")
    except OSError as exc:
        raise AppleLocalBuildError("Could not create a private Apple on-device build directory.") from exc
    with build as directory:
        root = Path(directory)
        helper = root / "nexus-apple-local"
        try:
            subprocess.run(
                [
                    str(compiler), "-parse-as-library", "-target", "arm64-apple-macosx26.0",
                    "-sdk", str(sdk), "-tools-directory", str(tools),
                    "-module-cache-path", str(root / "module-cache"), str(SWIFT_SOURCE), "-o", str(helper),
                ],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                cwd=root, env={"PATH": f"{tools}:/usr/bin:/bin", "TMPDIR": directory}, shell=False,
                timeout=BUILD_TIMEOUT_SECONDS, check=True,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise AppleLocalBuildError(
                "The bundled Apple on-device helper did not build with the installed macOS SDK."
            ) from exc
        if helper.is_symlink() or not helper.is_file() or not os.access(helper, os.X_OK):
            raise AppleLocalBuildError("The Apple on-device build did not produce an executable helper.")
        yield _AppleLocalAdapter(helper)


class _AppleLocalAdapter(ProviderAdapter):
    provider_id = APPLE_LOCAL_ID
    display_name = "Apple Foundation Models (on-device)"

    def __init__(self, helper: Path) -> None:
        self._helper = helper
        self._inference = threading.Lock()

    def _run(self, mode: str, payload: bytes, timeout: float) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(
            [str(self._helper), mode],
            input=payload,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            cwd="/",
            env={},
            shell=False,
            timeout=timeout,
            check=False,
        )

    def _availability(self) -> tuple[bool, str]:
        try:
            result = self._run("probe", b"", 2)
        except subprocess.TimeoutExpired:
            return False, "The Apple on-device availability check timed out."
        except OSError:
            return False, "The Apple on-device helper could not be started."
        if result.returncode == 0 and result.stdout == b"":
            return True, "The Apple on-device model is available for exact-preview assignments."
        return False, UNAVAILABLE.get(result.returncode, "The Apple on-device availability check failed.")

    def probe(self) -> ProviderInfo:
        available, note = self._availability()
        return ProviderInfo(
            id=self.provider_id,
            display_name=self.display_name,
            integration_kind="apple_on_device",
            integration_summary=f"One Apple on-device model via {MODEL}. Per-Agent Assignments only.",
            documented_command=None,
            binary_name=None,
            binary_path=None,
            availability=AVAILABILITY_AVAILABLE if available else AVAILABILITY_LOCAL_UNAVAILABLE,
            cost_policy=COST_FREE_VERIFIED,
            cost_note=COST_NOTE,
            auth_verified=False,
            auth_note="No provider account or credentials required.",
            supports_headless=True,
            supports_json_output=False,
            limitations=[
                "One local model. A second independent real provider is still required for acceptance.",
                "Shared Prompt and Handoff cannot invoke this integration.",
                "12,000 UTF-8 input bytes, 256 generated tokens, 8,192 output bytes and at most 60 seconds per inference.",
                "One inference at a time per NEXUS server. A concurrent request receives a busy error.",
            ],
            doc_url="https://developer.apple.com/documentation/foundationmodels/systemlanguagemodel",
            safety_profile="on_device_no_tools",
            safety_verified=True,
            safety_note=SCOPE_NOTE,
            readiness={
                "overall_status": "ready_local" if available else "local_unavailable",
                "ready": available,
                "live_invocation_allowed": available,
                "summary": note,
                "checks": {
                    "installation": {"status": "available" if available else "unavailable", "verified": available, "note": note},
                    "auth_and_entitlement": {"status": "not_applicable", "verified": True, "note": "No account required."},
                    "no_overage_cost_guarantee": {"status": "on_device", "verified": True, "note": COST_NOTE},
                    "tool_and_workspace_scope": {"status": "no_model_tools", "verified": True, "note": SCOPE_NOTE},
                },
            },
        )

    def invoke(self, request: ProviderRequest) -> ProviderResponse:
        started = time.monotonic()

        def reply(status: str, code: str | None = None, message: str | None = None, *,
                  content: str = "") -> ProviderResponse:
            return ProviderResponse(
                provider_id=self.provider_id,
                status=status,
                error_code=code,
                error_message=message,
                content=content,
                model=MODEL if status == STATUS_COMPLETED else None,
                latency_ms=int((time.monotonic() - started) * 1000),
                cost_note=COST_NOTE,
            )

        if request.kind != "assignments" or not request.metadata.get("assignment_fingerprint"):
            return reply(STATUS_DISABLED_POLICY, "exact_assignment_required", ASSIGNMENT_REQUIRED)
        try:
            payload = request.prompt.encode("utf-8")
        except UnicodeError:
            return reply(STATUS_ERROR, "invalid_local_input", "The exact assignment could not be encoded.")
        if not payload or len(payload) > MAX_INPUT_BYTES:
            return reply(STATUS_ERROR, "local_input_limit", "The exact assignment exceeds the local input limit or is empty.")
        if request.metadata.get("outgoing_prompt_sha256") != sha256_text(request.prompt):
            return reply(STATUS_DISABLED_POLICY, "exact_assignment_required", ASSIGNMENT_REQUIRED)
        if not 0 < request.timeout_seconds <= 300:
            return reply(STATUS_ERROR, "invalid_local_timeout", "The on-device timeout is invalid.")
        if not self._inference.acquire(blocking=False):
            return reply(STATUS_ERROR, "local_model_busy", "The Apple on-device model is busy with another NEXUS request.")
        try:
            result = self._run("respond", payload, min(request.timeout_seconds, MAX_TIMEOUT_SECONDS))
        except subprocess.TimeoutExpired:
            return reply(STATUS_TIMEOUT, "local_model_timeout", "The Apple on-device inference timed out.")
        except OSError:
            return reply(STATUS_UNAVAILABLE, "local_helper_unavailable", "The Apple on-device helper could not be started.")
        finally:
            self._inference.release()

        if result.returncode in UNAVAILABLE:
            return reply(STATUS_UNAVAILABLE, "local_model_unavailable", UNAVAILABLE[result.returncode])
        if result.returncode != 0:
            return reply(STATUS_ERROR, "local_generation_failed", "Apple on-device inference failed or returned no usable text.")
        try:
            output = result.stdout.decode("utf-8") if len(result.stdout) <= MAX_OUTPUT_BYTES else ""
        except UnicodeError:
            output = ""
        if not output.strip():
            return reply(STATUS_ERROR, "invalid_local_output", "The Apple on-device helper returned invalid or empty text.")
        return reply(STATUS_COMPLETED, content=output)
