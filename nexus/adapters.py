"""Extensible provider adapter interface and documented local CLI adapters.

Important honesty & safety guarantees:
- Startup detection checks binary presence only via shutil.which(); it never runs
  live auth probes, network calls, or external commands during discovery.
- auth_verified is always False because NEXUS does not probe or manage credentials.
- No adapter claims zero cost unless verified; all 5 real providers default to
  cost_policy="unknown" and are hard-disabled in ExecutionPolicy.
- Production CLI adapters refuse before spawning a subprocess; retained
  command templates are unused and are not a verified safety boundary.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
import json
import shutil
import subprocess
from typing import Any, Callable

from .models import (
    AVAILABILITY_AVAILABLE,
    AVAILABILITY_MISSING_CLI,
    AVAILABILITY_UNSUPPORTED,
    COST_UNKNOWN,
    LIVE_EXECUTION_DISABLED_REASON,
    ProviderInfo,
    ProviderRequest,
    ProviderResponse,
    STATUS_DISABLED_POLICY,
    STATUS_UNSUPPORTED,
    build_provider_readiness,
)

SubprocessRunner = Callable[..., subprocess.CompletedProcess[str]]


class ProviderAdapter(ABC):
    """Abstract interface that every NEXUS provider adapter must implement."""

    provider_id: str
    display_name: str
    aliases: tuple[str, ...] = ()

    @abstractmethod
    def probe(self) -> ProviderInfo:
        """Inspect local availability honestly without making live network calls."""

    @abstractmethod
    def invoke(self, request: ProviderRequest) -> ProviderResponse:
        """Execute a single attributed request and return a normalized ProviderResponse."""


class DocumentedCliAdapter(ProviderAdapter):
    """Base adapter for official, documented headless CLI integrations.

    Subclasses define only fixed command templates and output parsers. User input
    is passed exclusively as a prompt payload (via stdin or as the value of a
    dedicated prompt flag / positional arg after `--`), never through a shell.
    """

    binary_name: str
    documented_command: str
    integration_summary: str
    cost_note: str
    auth_note: str
    safety_profile: str
    safety_note: str
    doc_url: str
    limitations: list[str]
    supports_json_output: bool = True
    cost_policy: str = COST_UNKNOWN
    safety_verified: bool = False

    def __init__(
        self,
        *,
        which: Callable[[str], str | None] = shutil.which,
        runner: SubprocessRunner = subprocess.run,
    ) -> None:
        self._which = which
        self._runner = runner

    def _resolve_binary(self) -> str | None:
        return self._which(self.binary_name)

    def probe(self) -> ProviderInfo:
        binary_path = self._resolve_binary()
        availability = AVAILABILITY_AVAILABLE if binary_path else AVAILABILITY_MISSING_CLI
        readiness = build_provider_readiness(
            availability=availability,
            supports_headless=True,
            safety_profile=self.safety_profile,
            safety_note=self.safety_note,
            is_test_only=False,
            binary_name=self.binary_name,
            binary_path=binary_path,
        )
        return ProviderInfo(
            id=self.provider_id,
            display_name=self.display_name,
            integration_kind="cli_headless",
            integration_summary=self.integration_summary,
            documented_command=self.documented_command,
            binary_name=self.binary_name,
            binary_path=binary_path,
            availability=availability,
            cost_policy=self.cost_policy,
            cost_note=self.cost_note,
            auth_verified=False,
            auth_note=self.auth_note,
            supports_headless=True,
            supports_json_output=self.supports_json_output,
            limitations=list(self.limitations),
            doc_url=self.doc_url,
            is_test_only=False,
            safety_profile=self.safety_profile,
            safety_verified=self.safety_verified,
            safety_note=self.safety_note,
            readiness=readiness,
        )

    @abstractmethod
    def build_command(self, binary_path: str, prompt: str) -> tuple[list[str], str | None]:
        """Return (argv_list, stdin_text_or_none) for a safe shell=False execution."""

    @abstractmethod
    def parse_output(self, stdout: str, stderr: str) -> tuple[str, str | None, dict[str, Any]]:
        """Parse CLI stdout/stderr into (content_text, model_or_none, metadata_dict)."""

    def invoke(self, request: ProviderRequest) -> ProviderResponse:
        # Hard fail-closed gate at the direct adapter entry point:
        # never spawn a production provider subprocess or transmit anything
        # in this prototype, even if called directly bypassing ExecutionPolicy.
        return ProviderResponse(
            provider_id=self.provider_id,
            status=STATUS_DISABLED_POLICY,
            error_code="live_execution_hard_disabled",
            error_message=f"{self.display_name} cannot be executed: {LIVE_EXECUTION_DISABLED_REASON}",
            latency_ms=0,
            cost_note=self.cost_note,
            raw_metadata={
                "live_execution_hard_disabled": True,
                "subprocess_spawned": False,
                "binary_name": self.binary_name,
            },
        )


def _extract_text_from_json(payload: dict[str, Any], keys: tuple[str, ...]) -> str | None:
    for key in keys:
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value
    return None


class AntigravityAdapter(DocumentedCliAdapter):
    """Adapter for Google Antigravity CLI documented headless mode (`agy -p`)."""

    provider_id = "antigravity"
    display_name = "Antigravity"
    aliases = ("agy",)
    binary_name = "agy"
    documented_command = "agy --sandbox -p <prompt> --output-format json"
    integration_summary = "Documented Antigravity CLI headless print mode (`agy -p`) with `--sandbox`."
    cost_note = (
        "Depends on your Antigravity account plan, Workspace quota, AI credits, or PAYG billing. "
        "Cost is not verified as zero."
    )
    auth_note = (
        "Not verified (no live probe). Requires prior interactive `agy` authentication "
        "or documented ADC configuration (`AGY_ADC_AUTH=true`)."
    )
    safety_profile = "no_documented_no_tool_mode"
    safety_note = (
        "Antigravity CLI docs list `--sandbox` and `settings.json` `toolPermission`, but do not "
        "document a CLI flag to disable all tools or override `toolPermission` (`always-proceed`) "
        "in headless mode. The unused template omits `--dangerously-skip-permissions`. Live execution is hard-disabled "
        "in this prototype."
    )
    doc_url = "https://antigravity.google/docs/cli/reference.md"
    limitations = [
        "CLI binary `agy` is checked via PATH only; live behavior is unverified when `agy` is not installed.",
        "No documented strict no-tool CLI flag exists; user `settings.json` policies may expose tools.",
        "Sandbox backend (Seatbelt/nsjail/AppContainer) is never assumed without local verification.",
        "JSON response envelope keys may vary by CLI version; falls back to plain text only if stdout is not JSON.",
        "Live execution is hard-disabled for both unverified cost and unverified tool/sandbox safety.",
    ]

    def build_command(self, binary_path: str, prompt: str) -> tuple[list[str], str | None]:
        return ([binary_path, "--sandbox", "-p", prompt, "--output-format", "json"], None)

    def parse_output(self, stdout: str, stderr: str) -> tuple[str, str | None, dict[str, Any]]:
        if not stdout:
            raise ValueError("CLI returned empty stdout.")
        try:
            data = json.loads(stdout)
        except json.JSONDecodeError:
            return stdout, None, {"output_format": "text_fallback"}
        if not isinstance(data, dict):
            return stdout, None, {"output_format": "text_fallback"}
        if data.get("is_error") or data.get("error"):
            err = data.get("error") or data.get("result") or "Provider reported an error."
            raise ValueError(str(err))
        content = _extract_text_from_json(data, ("response", "result", "text", "content", "output"))
        if content is None:
            content = json.dumps(data, ensure_ascii=False, indent=2)
        model = data.get("model") if isinstance(data.get("model"), str) else None
        meta = {k: v for k, v in data.items() if k not in ("response", "result", "text", "content", "output")}
        meta["output_format"] = "json"
        return content, model, meta


class ClaudeAdapter(DocumentedCliAdapter):
    """Adapter for Claude Code CLI documented headless mode (`claude -p`)."""

    provider_id = "claude"
    display_name = "Claude"
    aliases = ("claude-code",)
    binary_name = "claude"
    documented_command = (
        "claude -p <prompt> --output-format json --permission-mode dontAsk "
        "--disallowedTools Bash,Edit,Write,MultiEdit,NotebookEdit,WebFetch,WebSearch"
    )
    integration_summary = (
        "Documented Claude Code CLI headless print mode (`claude -p`) with `dontAsk` and "
        "mutating/exec/network tools disallowed."
    )
    cost_note = (
        "Depends on Claude subscription or metered Anthropic API billing. "
        "Cost is not verified as zero."
    )
    auth_note = (
        "Not verified (no live probe). Requires prior local Claude Code authentication."
    )
    safety_profile = "least_privilege_unverified"
    safety_note = (
        "The unused command template specifies `--permission-mode dontAsk` and lists as disallowed Bash/Edit/Write/MultiEdit/NotebookEdit/"
        "WebFetch/WebSearch. However, `dontAsk` still permits working-directory reads and a static "
        "denylist does not prove MCP servers or future built-in tools are disabled. Live execution is hard-disabled."
    )
    doc_url = "https://docs.anthropic.com/en/docs/claude-code/cli-usage"
    limitations = [
        "CLI binary `claude` is checked via PATH only; live behavior is unverified when not installed.",
        "Template does not include `bypassPermissions` or `--dangerously-skip-permissions`.",
        "Static `--disallowedTools` list cannot guarantee blocking unknown MCP or future tool names.",
        "Live execution is hard-disabled for both unverified cost and unverified tool/sandbox safety.",
    ]

    def build_command(self, binary_path: str, prompt: str) -> tuple[list[str], str | None]:
        return (
            [
                binary_path,
                "-p",
                prompt,
                "--output-format",
                "json",
                "--permission-mode",
                "dontAsk",
                "--disallowedTools",
                "Bash,Edit,Write,MultiEdit,NotebookEdit,WebFetch,WebSearch",
            ],
            None,
        )

    def parse_output(self, stdout: str, stderr: str) -> tuple[str, str | None, dict[str, Any]]:
        if not stdout:
            raise ValueError("CLI returned empty stdout.")
        try:
            data = json.loads(stdout)
        except json.JSONDecodeError:
            return stdout, None, {"output_format": "text_fallback"}
        if not isinstance(data, dict):
            return stdout, None, {"output_format": "text_fallback"}
        if data.get("is_error"):
            raise ValueError(str(data.get("result") or "Claude CLI returned is_error=true."))
        content = _extract_text_from_json(data, ("result", "response", "text", "content"))
        if content is None:
            raise ValueError("JSON output did not contain a text result field.")
        model = data.get("model") if isinstance(data.get("model"), str) else None
        meta = {
            "output_format": "json",
            "session_id": data.get("session_id"),
            "total_cost_usd": data.get("total_cost_usd"),
            "duration_ms": data.get("duration_ms"),
        }
        return content, model, {k: v for k, v in meta.items() if v is not None}


class GeminiAdapter(DocumentedCliAdapter):
    """Adapter for Gemini CLI documented headless mode (`gemini -p`)."""

    provider_id = "gemini"
    display_name = "Gemini"
    aliases = ("gemini-cli",)
    binary_name = "gemini"
    documented_command = "gemini --approval-mode=plan --sandbox -p <prompt> --output-format json"
    integration_summary = (
        "Documented Gemini CLI headless prompt mode (`gemini -p`) with read-only plan mode "
        "and `--sandbox`."
    )
    cost_note = (
        "Depends on account quota or metered Gemini API billing. "
        "Cost is not verified as zero."
    )
    auth_note = (
        "Not verified (no live probe). Requires prior local Gemini CLI authentication."
    )
    safety_profile = "plan_and_sandbox_unverified"
    safety_note = (
        "The unused command template specifies `--approval-mode=plan` (read-only) and `--sandbox`, and does not include `--yolo`. "
        "Legacy `--allowed-tools` is deprecated in favor of `~/.gemini/policies/`, and the active "
        "sandbox backend (Seatbelt/Docker/none) cannot be verified offline. Live execution is hard-disabled."
    )
    doc_url = "https://geminicli.com/docs/cli/headless/"
    limitations = [
        "CLI binary `gemini` is checked via PATH only; live behavior is unverified when not installed.",
        "Sandbox backend and `~/.gemini/policies/` rules are never assumed without local verification.",
        "Live exit-code handling remains unverified.",
        "Live execution is hard-disabled for both unverified cost and unverified tool/sandbox safety.",
    ]

    def build_command(self, binary_path: str, prompt: str) -> tuple[list[str], str | None]:
        return (
            [binary_path, "--approval-mode=plan", "--sandbox", "-p", prompt, "--output-format", "json"],
            None,
        )

    def parse_output(self, stdout: str, stderr: str) -> tuple[str, str | None, dict[str, Any]]:
        if not stdout:
            raise ValueError("CLI returned empty stdout.")
        try:
            data = json.loads(stdout)
        except json.JSONDecodeError:
            return stdout, None, {"output_format": "text_fallback"}
        if not isinstance(data, dict):
            return stdout, None, {"output_format": "text_fallback"}
        if isinstance(data.get("error"), dict):
            err_msg = data["error"].get("message") or str(data["error"])
            raise ValueError(err_msg)
        content = _extract_text_from_json(data, ("response", "result", "text"))
        if content is None:
            raise ValueError("JSON output did not contain a 'response' field.")
        model = None
        stats = data.get("stats") if isinstance(data.get("stats"), dict) else None
        meta: dict[str, Any] = {"output_format": "json"}
        if stats is not None:
            meta["stats"] = stats
        return content, model, meta


class CodexAdapter(DocumentedCliAdapter):
    """Adapter for OpenAI Codex CLI documented headless mode (`codex exec`)."""

    provider_id = "codex"
    display_name = "Codex"
    aliases = ("openai-codex",)
    binary_name = "codex"
    documented_command = "codex exec --json --sandbox read-only -"
    integration_summary = (
        "Documented OpenAI Codex CLI non-interactive mode (`codex exec`) with `--sandbox read-only` "
        "reading prompt from stdin."
    )
    cost_note = (
        "Depends on ChatGPT/Codex plan allowance or metered OpenAI API key billing. "
        "Cost is not verified as zero."
    )
    auth_note = (
        "Not verified (no live probe). Requires prior local Codex CLI authentication."
    )
    safety_profile = "read_only_sandbox_unverified"
    safety_note = (
        "The unused command template specifies `--sandbox read-only` and specifies prompt input over stdin (`-`), omitting "
        "`workspace-write` or `danger-full-access`. Live execution is hard-disabled; OS sandbox "
        "enforcement (Seatbelt/Landlock/Bubblewrap) and readable files/secrets are never assumed "
        "without local verification."
    )
    doc_url = "https://developers.openai.com/codex/cli/"
    limitations = [
        "CLI binary `codex` is checked via PATH only; live behavior is unverified when not installed.",
        "The unused command template specifies `--sandbox read-only` and specifies prompt input over stdin (`-`) to avoid argv flag injection.",
        "OS sandbox isolation is never assumed without local runtime verification.",
        "The unused JSONL parser extracts final agent message items; format changes across versions may require updates.",
        "Live execution is hard-disabled for both unverified cost and unverified tool/sandbox safety.",
    ]

    def build_command(self, binary_path: str, prompt: str) -> tuple[list[str], str | None]:
        return ([binary_path, "exec", "--json", "--sandbox", "read-only", "-"], prompt)

    def parse_output(self, stdout: str, stderr: str) -> tuple[str, str | None, dict[str, Any]]:
        if not stdout:
            raise ValueError("CLI returned empty stdout.")
        lines = [line.strip() for line in stdout.splitlines() if line.strip()]
        events: list[dict[str, Any]] = []
        last_message: str | None = None
        thread_id: str | None = None
        for line in lines:
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                return stdout, None, {"output_format": "text_fallback"}
            if not isinstance(event, dict):
                continue
            events.append(event)
            if event.get("type") == "thread.started" and isinstance(event.get("thread_id"), str):
                thread_id = event["thread_id"]
            if event.get("type") == "error":
                raise ValueError(str(event.get("message") or event))
            item = event.get("item")
            if isinstance(item, dict) and item.get("type") in ("agent_message", "assistant_message"):
                text = item.get("text")
                if isinstance(text, str) and text.strip():
                    last_message = text
            elif isinstance(event.get("message"), str) and event.get("message").strip():
                last_message = event["message"]
        if last_message is None:
            raise ValueError("JSONL stream did not include a final agent message item.")
        meta: dict[str, Any] = {
            "output_format": "jsonl",
            "event_count": len(events),
        }
        if thread_id:
            meta["thread_id"] = thread_id
        return last_message, None, meta


class ChatGPTUnsupportedAdapter(ProviderAdapter):
    """Honest placeholder adapter for consumer ChatGPT (no official headless CLI)."""

    provider_id = "chatgpt"
    display_name = "ChatGPT"
    aliases = ("chat-gpt",)

    def probe(self) -> ProviderInfo:
        readiness = build_provider_readiness(
            availability=AVAILABILITY_UNSUPPORTED,
            supports_headless=False,
            safety_profile="unsupported",
            safety_note="Unsupported integration; no CLI invocation exists.",
            is_test_only=False,
        )
        return ProviderInfo(
            id=self.provider_id,
            display_name=self.display_name,
            integration_kind="unsupported",
            integration_summary="No official documented headless CLI or local consumer API exists for ChatGPT.",
            documented_command=None,
            binary_name=None,
            binary_path=None,
            availability=AVAILABILITY_UNSUPPORTED,
            cost_policy=COST_UNKNOWN,
            cost_note=(
                "Consumer ChatGPT has no supported local headless integration. "
                "Separate paid OpenAI REST API (`openai` CLI) or Codex CLI are distinct products."
            ),
            auth_verified=False,
            auth_note="Unsupported integration; no authentication or session scraping is performed.",
            supports_headless=False,
            supports_json_output=False,
            limitations=[
                "NEXUS does not automate, scrape, or inject into the ChatGPT web/desktop UI.",
                "To integrate OpenAI models programmatically, use Codex CLI (separate adapter) or a dedicated paid API adapter (not enabled here).",
            ],
            doc_url="https://platform.openai.com/docs/overview",
            is_test_only=False,
            safety_profile="unsupported",
            safety_verified=False,
            safety_note="Unsupported integration; no CLI invocation exists.",
            readiness=readiness,
        )

    def invoke(self, request: ProviderRequest) -> ProviderResponse:
        return ProviderResponse(
            provider_id=self.provider_id,
            status=STATUS_UNSUPPORTED,
            error_code="integration_unsupported",
            error_message=(
                "ChatGPT consumer chat has no supported, documented headless integration. "
                "NEXUS does not scrape or automate browser sessions."
            ),
            latency_ms=0,
            cost_note="Unsupported integration.",
        )


class AdapterRegistry:
    """Extensible registry holding any number of ProviderAdapter instances (no 2-agent cap)."""

    def __init__(self, adapters: list[ProviderAdapter] | None = None) -> None:
        self._adapters: dict[str, ProviderAdapter] = {}
        self._alias_map: dict[str, str] = {}
        for adapter in adapters or []:
            self.register(adapter)

    def register(self, adapter: ProviderAdapter) -> None:
        pid = adapter.provider_id.strip().lower()
        if not pid:
            raise ValueError("Adapter provider_id must not be empty.")
        if pid in self._adapters:
            raise ValueError(f"Adapter '{pid}' is already registered.")
        self._adapters[pid] = adapter
        self._alias_map[pid] = pid
        for alias in getattr(adapter, "aliases", ()):
            clean_alias = alias.strip().lower()
            if clean_alias and clean_alias not in self._alias_map:
                self._alias_map[clean_alias] = pid

    def resolve_id(self, name: str) -> str | None:
        return self._alias_map.get(name.strip().lower())

    def get(self, provider_id: str) -> ProviderAdapter | None:
        resolved = self.resolve_id(provider_id)
        return self._adapters.get(resolved) if resolved else None

    def list_ids(self) -> list[str]:
        return list(self._adapters.keys())

    def probe_all(self) -> list[ProviderInfo]:
        return [adapter.probe() for adapter in self._adapters.values()]


def build_default_registry(
    *,
    which: Callable[[str], str | None] = shutil.which,
    runner: SubprocessRunner = subprocess.run,
) -> AdapterRegistry:
    """Build the default NEXUS registry with the 5 documented/honest provider adapters."""
    return AdapterRegistry(
        [
            AntigravityAdapter(which=which, runner=runner),
            ClaudeAdapter(which=which, runner=runner),
            GeminiAdapter(which=which, runner=runner),
            CodexAdapter(which=which, runner=runner),
            ChatGPTUnsupportedAdapter(),
        ]
    )
