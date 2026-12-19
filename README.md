# NEXUS (Local-First Multi-Provider Chat MVP)

**One optional Apple on-device model is available on supported Macs. External provider execution is hard-disabled. The two-provider acceptance test is still pending.**

NEXUS is a local-first orchestration MVP built with the Python 3 standard library and vanilla browser assets, with an optional Swift helper (no package downloads, no external CDNs). It provides a single chat UI and HTTP API for addressing **any combination** of configured provider adapters concurrently — with **no two-agent limit** — alongside attributed responses/errors, durable SQLite conversation/event history, bounded multi-turn context snapshots, and targeted handoffs with provenance.

## Quick Start

Requires Python 3.12+ (tested with Python 3.12.7). Zero pip installs are needed.

```bash
python3 -m nexus
```

Open `http://127.0.0.1:8765/` in your browser.

Common options:

```bash
# Default DB location uses standard local user application-data directory:
#   macOS:   ~/Library/Application Support/NEXUS/nexus.db
#   Linux:   $XDG_DATA_HOME/nexus/nexus.db (or ~/.local/share/nexus/nexus.db)
#   Windows: %LOCALAPPDATA%\NEXUS\nexus.db
# Override explicitly anytime (existing relative data/ files are never moved or deleted):
python3 -m nexus --host 127.0.0.1 --port 8765 --db path/to/nexus.db \
  --max-context-messages 12 --max-context-chars 8000

# Legacy relative database (if you already have one) can still be opened explicitly:
python3 -m nexus --db data/nexus.db

# External provider execution is hard-disabled in this prototype.
# Passing --enable-live-providers, --allow-unverified-tool-safety, or --allow-provider
# is explicitly rejected with exit code 2.
```

Storage: On POSIX, a new database is requested with mode `0600` and its new
immediate directory with `0700` (subject to umask). Existing files and
directories are not chmodded or moved. Ancestor directories, SQLite sidecars,
symlinks, ACLs, sync and backups can affect access; other platforms differ.
This is not encryption or an isolation boundary. Verify your chosen location.

Run the offline test suite (uses explicitly test-only fake adapters; makes zero live calls):

```bash
python3 -m compileall -q nexus tests
python3 -m unittest discover -s tests -v
```

## Optional Apple on-device model

On an Apple Silicon Mac with macOS 26 or later, an already available Apple Intelligence model, and installed Apple Command Line Tools with a macOS 26 or later SDK, run:

```bash
python3 -m nexus --enable-apple-local
```

The flag builds the bundled `nexus/swift/NexusAppleLocal.swift` with the fixed Apple Command Line Tools installation under `/Library/Developer/CommandLineTools`. NEXUS uses a private temporary build directory and removes it when the server exits normally or startup fails. If compilation fails, startup exits with an error. A build that succeeds on a device where the model is unavailable is shown as unavailable. The Apple integration takes no executable path from flags, environment, or HTTP. This boundary assumes the project and installed system toolchain are trusted. It provides no protection against someone modifying the project itself.

Select **Apple Foundation Models (on-device)** (`apple-local`) in **Per-Agent Assignments**, enter the task, and use **Preview exact outgoing** before sending. Shared Prompt and Handoff cannot invoke Apple. Both existing assignment fingerprints must match. NEXUS pipes only the exact previewed UTF-8 text to a fresh `LanguageModelSession` using `SystemLanguageModel.default`, with no tools, workspace context, or cloud fallback. Completed prior messages can appear in that text when the preview discloses them. [Apple SystemLanguageModel documentation](https://developer.apple.com/documentation/foundationmodels/systemlanguagemodel)

The helper accepts up to 12,000 UTF-8 input bytes, generates at most 256 tokens, and returns up to 8,192 UTF-8 output bytes. Oversized input is rejected without truncation. The model can still reject requests that exceed its token context window. The separate availability check has a two-second timeout, and inference uses the requested timeout capped at 60 seconds. Each server runs at most one Apple inference at a time and reports overlapping requests as busy. The result is attributed to Apple and stored in the conversation like other successful replies. It uses no metered provider API or account.

This is one model. ChatGPT, Codex, Antigravity, Gemini, and Claude have no connected execution path. The outstanding acceptance test needs two independently connected real providers, each with verified no-overage cost and tool/workspace confinement. Both must complete distinct assignments in one shared conversation, with attributed replies and verified per-target prompt isolation. Multiple roles using Apple's model and offline fakes cannot satisfy that test.

Ollama with `qwen3:4b` is an offline-reviewed candidate for a second independent local integration. Its offline codec is exercised with fakes. The inert adapter is absent from the production registry and refuses direct invocation. [Ollama setup and conformance plan](docs/ollama-local-conformance.md)

## Provider Matrix & Least-Privilege CLI Review

External CLI detection checks binary existence via `shutil.which` only. NEXUS never runs live auth probes, network calls, or credential setup, and **never assumes a sandbox works without local verification**.

| Provider | Adapter ID | Binary | Unverified, unused command template | Local Status | Cost Policy | Safety Profile (`safety_verified`) | Execution |
| --- | --- | --- | --- | --- | --- | --- | --- |
| Antigravity | `antigravity` (`agy`) | `agy` | `agy --sandbox -p <prompt> --output-format json` | **Missing CLI** (`unavailable`) | `unknown` | `no_documented_no_tool_mode` (`False`) | **Hard-disabled** |
| Claude | `claude` | `claude` | `claude -p <prompt> --output-format json --permission-mode dontAsk --disallowedTools Bash,Edit,Write,MultiEdit,NotebookEdit,WebFetch,WebSearch` | **Missing CLI** (`unavailable`) | `unknown` | `least_privilege_unverified` (`False`) | **Hard-disabled** |
| Gemini | `gemini` | `gemini` | `gemini --approval-mode=plan --sandbox -p <prompt> --output-format json` | **Missing CLI** (`unavailable`) | `unknown` | `plan_and_sandbox_unverified` (`False`) | **Hard-disabled** |
| Codex | `codex` | `codex` | `codex exec --json --sandbox read-only -` (prompt via stdin) | **Missing CLI** (`unavailable`) | `unknown` | `read_only_sandbox_unverified` (`False`) | **Hard-disabled** |
| ChatGPT | `chatgpt` | None | None (no official headless consumer CLI) | **Unsupported** (`unsupported`) | `unknown` | `unsupported` (`False`) | **Always blocked** |

### Why Live CLI Execution Is Hard-Disabled
- **Antigravity (`agy`):** Public docs list `--sandbox` and `settings.json` `toolPermission`, but do not document a CLI flag to disable all tools or override `toolPermission: always-proceed` in headless mode. The unused template omits `--dangerously-skip-permissions`.
- **Claude (`claude`):** The unused template specifies `--permission-mode dontAsk` and a mutating/exec/network `--disallowedTools` list (never `bypassPermissions` / `--dangerously-skip-permissions`), but `dontAsk` still permits working-directory reads and a static denylist cannot prove MCP servers or future built-in tools are blocked.
- **Gemini (`gemini`):** The unused template specifies `--approval-mode=plan` (read-only) and `--sandbox` (never `--yolo`). Legacy `--allowed-tools` is deprecated in favor of `~/.gemini/policies/`, and the active sandbox backend (Seatbelt/Docker/none) cannot be verified offline.
- **Codex (`codex`):** The unused template specifies `--sandbox read-only` and specifies prompt input over stdin (`-`) — never `workspace-write` or `danger-full-access` — yet OS-level sandbox enforcement (Seatbelt/Landlock/Bubblewrap) and readable secrets are never assumed without local runtime verification.
- **ChatGPT (`chatgpt`):** Consumer ChatGPT has no official documented headless CLI or local consumer API; NEXUS does not scrape or automate browser sessions.

> **Hard-disabled live execution (no bypass flags):** External provider execution remains hard-disabled across all production paths:
> 1. CLI flags `--enable-live-providers`, `--allow-unverified-tool-safety`, and `--allow-provider` are rejected (`exit 2`).
> 2. `ExecutionPolicy(allow_unknown_or_paid=True)` and `ExecutionPolicy(allow_unverified_tool_safety=True)` raise `ValueError`, and `evaluate()` still refuses external CLI execution with `live_execution_hard_disabled` even if mutated directly.
> 3. `DocumentedCliAdapter.invoke()` refuses before spawning any subprocess (`live_execution_hard_disabled`, `subprocess_spawned: false`).
> 4. Prompt and assignment previews disclose outgoing text only — they do **not** confine provider tools, file reads, network access, or costs.

### Provider Readiness Breakdown (No Private Account Details)
Every external provider exposes a structured `readiness` object in `GET /api/providers` and in the UI **Provider Info** drawer with five independent checks:
- `supported_interface` (`documented_unverified`, `unsupported`, or `test_only`)
- `installation` (`binary_found_unverified`, `binary_missing`, `not_applicable`, or `test_only`)
- `auth_and_entitlement` (`unverified` — no live probe; no private account details stored)
- `no_overage_cost_guarantee` (`unverified` — zero additional spend cannot be guaranteed yet)
- `tool_and_workspace_scope` (documented safety profile, `verified: false`, plus preview confinement caveat)

All five external providers report `ready: false` and `live_invocation_allowed: false`. Consumer ChatGPT UI is explicitly `unsupported`.

## Multi-Turn Context Snapshots & UI Disclosure

Each normal `dispatch_prompt` atomically (inside a single SQLite `BEGIN IMMEDIATE` transaction):
1. Captures a deterministic snapshot cutoff (`cutoff_rowid`) of **prior completed** dialogue messages (`role in {user, assistant, handoff}` and `status == "completed"`) committed *before* that prompt.
2. Excludes `error`, `timeout`, `unavailable`, `unsupported`, `disabled_policy`, `pending`, and non-dialogue (`system`) entries.
3. Enforces deterministic bounds (`--max-context-messages`, default `12`; `--max-context-chars`, default `8000`; per-message cap `2000` chars with `\n…[truncated]` marker while keeping `content_sha256` computed over the full durable message text), packing a contiguous newest-first suffix in chronological order without silently skipping middle turns.
4. Prevents concurrent leakage: messages committed *after* `cutoff_rowid` (such as slower sibling runs finishing later) never leak into an already-started run's snapshot.
5. Attaches explicit attribution (`id`, `role`, `sender_name`, `sender_id`, `created_at`, `sha256`, optional `handoff_from`, `truncated`) inside `[NEXUS CONVERSATION CONTEXT SNAPSHOT]`, marking historical turns as context data rather than system instructions.
6. Persists compact snapshot metadata on the user message and `dispatch.started` event.

Targeted handoffs (`POST /api/conversations/{id}/handoff`) preserve their separate provenance-tracked `[NEXUS HANDOFF ENVELOPE]` (with SHA-256 hash and multi-hop chain lineage) and do not mix unrelated dialogue history or errors.

The UI discloses the exact bounded attributed block (`transmitted_context_text`, no snippet truncation) above the composer via `GET /api/conversations/{id}/context-preview`, along with its SHA-256 **`context_fingerprint`**.

### Preview-Bound Submission (No Unseen Text After Preview)
- Every normal dispatch (`POST /api/conversations/{id}/messages`) **requires** `expected_context_fingerprint` (missing or empty returns HTTP `400 missing_context_fingerprint`).
- Brand-new empty conversations also return a deterministic empty `context_preview` (with `transmitted_context_text: ""` and a 64-char SHA-256 fingerprint) from `POST /api/conversations` and `GET /api/conversations/{id}/context-preview`.
- While drafting, the UI **pins** the loaded preview fingerprint instead of silently replacing it during background polling (it flags when new events arrive and offers a **Refresh preview** button).
- Inside the SQLite `BEGIN IMMEDIATE` transaction, `store.begin_prompt_dispatch()` recomputes the snapshot and compares fingerprints using `hmac.compare_digest`. If anything changed, it rolls back immediately (**no user message written, no run created, no provider called**) and returns HTTP **`409 stale_context_preview`** with the refreshed `context_preview`.
- On `409`, the UI preserves the user's draft prompt, opens the refreshed **exact context** panel, and requires the user to deliberately resend.
- The exact context preview panel opens **by default** when selecting or creating a conversation, stays bounded and scrollable (`max-height: 180px`), and can be collapsed by the user while remaining on that conversation.
- Targeted handoffs (`POST /api/conversations/{id}/handoff`) continue binding directly to `source_message_id` and its provenance SHA-256 unchanged.

## Per-Agent Assignment Mode (Same Shared Chat)

Alongside **Shared Prompt** mode, NEXUS supports **Per-Agent Assignments** so you can send distinct tasks to any subset of selected providers concurrently **within the same conversation** (never creating separate conversations implicitly) and change which agents are targeted from turn to turn:

- **No cross-leak of new assignments:** Each selected agent receives **only** the explicitly disclosed shared prior completed context snapshot plus **its own** new assignment — never the other agents' new assignments.
- **Exact per-target preview & dual fingerprint binding:**
  - `POST /api/conversations/{id}/assignment-preview` (CSRF/Host/Origin protected, zero writes) returns the exact `outgoing_prompt`, `assignment_sha256`, `outgoing_sha256`, and `outgoing_chars` for each selected target, plus **`context_fingerprint`** and **`assignment_fingerprint`** (binding the sorted target list, exact assignment texts, exact outgoing prompts, and atomic shared context snapshot).
  - `POST /api/conversations/{id}/assignments` requires both `expected_context_fingerprint` and `expected_assignment_fingerprint` and atomically recomputes/verifies both inside a SQLite `BEGIN IMMEDIATE` transaction.
  - Any mismatch (concurrent completion arrived, targets changed, or task text edited) rolls back immediately (**zero messages, runs, events, or provider calls**) and returns HTTP **`409 stale_assignment_preview`** with the refreshed preview; the UI preserves all per-agent drafts and requires deliberate resend.
- **Shared-context honesty disclosure:** Both the UI and API explicitly disclose that **completed prior assignments and replies from this shared conversation may appear in later shared context snapshots**.
- **Validation & attribution:** Empty dicts, whitespace-only tasks, unknown targets, alias collisions (e.g., `antigravity` and `agy` together), and non-string values are rejected (`400`). Completed trigger messages render each target's assigned task individually with its own SHA-256 badge, and replies remain attributed to their provider and run.
- **Honest limitations:**
  - Assignments are stored together in one shared conversation timeline; if a task contains sensitive text you never want other agents to see in future turns, use a separate conversation manually (there is no automatic private per-agent history isolation across later turns yet).
  - Same offline limitations apply: real CLIs (`agy`, `claude`, `gemini`, `codex`) were not found on the development PATH during offline review, live execution is hard-disabled (or reports a missing CLI first), and ChatGPT remains `unsupported`.

## Read-Only Git Workspace Inspection & Isolation Plan (Planning Only)

The **Workspace Plan** drawer tab (`POST /api/workspace/inspect-and-plan`, protected by the same loopback/Host/Origin/CSRF checks) lets users explicitly paste an absolute directory path to inspect Git metadata and generate a **non-executing** per-agent isolation plan:

- **Zero automatic discovery:** No scanning of home directories, parent directories, `cwd`, or sibling repositories. Relative paths, NUL bytes, non-directories, non-repositories, and broken symlinks fail safely.
- **Fail-closed on working-tree status (no `git status` invocation):** Runs only metadata commands (`rev-parse`, `symbolic-ref`, `worktree list --porcelain`), returns no filenames or file contents, never writes to SQLite, and never sends workspace data to any provider. **`git status` is intentionally NOT invoked** in this milestone because repository-configured clean filters can execute arbitrary code and write files even with optional locks, fsmonitor, and hooks disabled. Working-tree state is therefore reported honestly as `unknown_not_inspected` (`clean: null`), and `plan_ready_for_future_review` is always `false`.
- **Sanitized, shell-free Git execution:** Builds a minimal allowlisted environment from scratch (drops all inherited `GIT_*`, `HOME`, `XDG_CONFIG_HOME`, `SSH_ASKPASS`, `PAGER`, and `EDITOR` variables so `GIT_DIR`/`GIT_WORK_TREE`/`GIT_INDEX_FILE`/`GIT_CONFIG_*` cannot redirect inspection or inject config), uses `shell=False`, fixed timeout (`5s`), `GIT_OPTIONAL_LOCKS=0`, `GIT_TERMINAL_PROMPT=0`, `GIT_CONFIG_NOSYSTEM=1`, `GIT_CONFIG_GLOBAL=<devnull>`, `GIT_ATTR_NOSYSTEM=1`, `LC_ALL=C`, `-c core.fsmonitor=false`, `-c core.hooksPath=<devnull>`, `-c core.pager=cat`, and `-c submodule.recurse=false`. Zero Git writes are ever performed.
- **POST-only route:** `/api/workspace/inspect-and-plan` is registered **only** on `POST` (protected by `Host`, `Origin`, `Sec-Fetch-Site`, and `X-NEXUS-CSRF` checks); `GET` is rejected (`404`).
- **Honest scope:** Submodules are unchecked (`submodule.recurse=false`); repos with `.gitmodules` are noted explicitly via stat-only check (file contents are not opened).
- **Clear planning-only disclosure:** Plans explicitly report `executed: false`, `creates_git_writes: false`, `sent_to_providers: false`, and `not_created: true` for every agent.
- **Worktrees are NOT a security sandbox:** Both the API and UI state prominently that Git worktrees share the same `.git` object database, refs, config, and hooks and run with full host user permissions unless isolated externally (e.g., container/VM/OS sandbox).

## Architecture

- [`nexus/workspace.py`](nexus/workspace.py) — Explicit-path validation, hardened read-only Git metadata inspection, and non-executing per-agent worktree isolation planner.
- [`nexus/models.py`](nexus/models.py) — Dataclasses, `ExecutionPolicy` (cost + safety fail-closed gates), context snapshot formatting/summary helpers, assignment preview/fingerprint helpers, and handoff provenance builders.
- [`nexus/adapters.py`](nexus/adapters.py) — Extensible `ProviderAdapter` interface, `DocumentedCliAdapter` (`shell=False`, least-privilege fixed argv lists), honest `ChatGPTUnsupportedAdapter`, and `AdapterRegistry`.
- [`nexus/store.py`](nexus/store.py) — Thread-safe SQLite store (`WAL`, `synchronous=FULL`, foreign keys) with atomic `begin_prompt_dispatch()` and `capture_context_snapshot()`.
- [`nexus/orchestrator.py`](nexus/orchestrator.py) — Policy gate evaluation, `@mention` parsing, concurrent `ThreadPoolExecutor` dispatch (no 2-agent limit), fault isolation, context previews, and targeted handoffs.
- [`nexus/server.py`](nexus/server.py) — Hardened loopback-only `ThreadingHTTPServer`, REST API (including `/api/conversations/{id}/context-preview`), static allowlist, and CSRF/Host/Origin security checks.
- [`nexus/static/`](nexus/static/) — Vanilla HTML/CSS/JS local UI using safe DOM construction (`textContent` only; no `innerHTML` with dynamic data).
- [`nexus/testing/fake_adapters.py`](nexus/testing/fake_adapters.py) — Explicitly labeled `TEST-ONLY` fake adapters used strictly in offline tests.

## Security Controls

- **Loopback-only binding:** Refuses `0.0.0.0`, `::`, LAN IPs, and non-loopback hostnames.
- **State-changing protection:** `Host` check (loopback + exact port), `Origin`/`Sec-Fetch-Site` check, constant-time `X-NEXUS-CSRF` header, `Content-Type: application/json`, and `1 MiB` body size limit.
- **No arbitrary shell execution:** `shell=False` with hardcoded binary/flag templates; no user-supplied commands or flags.
- **Secret hygiene in repo:** `.gitignore` ignores local `data/`, `*.db*`, `.env`, `.env.*` (except `.env.example`), `*.pem`, `*.key`, `*.p12`, `*.pfx`, `*.jks`, `*.keystore`, `*.secret`, `*.token`, SSH key names (`id_rsa*`, `id_ed25519*`, `id_ecdsa*`), `credentials.json`, and `secrets.json`.
- **Hardened headers & XSS safety:** Strict CSP (`default-src 'self'; script-src 'self'; style-src 'self'`), `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`, `Cache-Control: no-store`, and `textContent`-only DOM rendering.

## Verified vs. Unverified Capabilities

### Verified (offline tests)
- Multi-turn context snapshots: empty Turn 1, attributed Turn 2+, strict exclusion of `error`/`timeout`/`unavailable`/`unsupported`/`disabled_policy`/`system`, deterministic `max_context_messages`/`max_context_chars`/`max_context_message_chars` bounds, full-content SHA-256 hashes on truncated messages, and strict cutoff concurrency isolation (in-flight slow run and concurrent fast run never leak into each other).
- Preview-bound submission: exact `transmitted_context_text` returned verbatim, missing fingerprint rejected (`400`), stale fingerprint race rejected atomically (`409 stale_context_preview`) with zero messages/runs/events written and zero provider calls, empty-conversation fingerprint binding, and exact match on valid resend.
- Default DB path selection (`macOS` Application Support, `Linux` absolute `XDG_DATA_HOME` and `~/.local/share` fallback, relative `XDG_DATA_HOME` ignored) with `--db` override preserved.
- Per-agent assignments: 4-provider concurrent dispatch via `threading.Barrier(4)`, byte-for-byte outgoing match against preview, strict zero cross-leak of sibling new assignments, switching target subsets across turns inside one shared conversation, validation of empty/whitespace/unknown/alias-collision/non-string payloads, CSRF + default-registry safety blocking, and `409 stale_assignment_preview` races (both assignment tampering and concurrent history change) with zero writes or provider calls.
- Read-only Git workspace inspection & planning (temporary repositories only): repo root/HEAD/unborn/detached/bare/subdirectory resolution, symlink disclosure and broken symlink rejection, invalid/relative/non-repo paths, missing `git`, timeout and `OSError` handling, minimal sanitized allowlist env blocking hostile inherited `GIT_*` vars, benign clean-filter sentinel regression proving `git status` is NOT invoked and filter code/writes do NOT run on same-size changed files, working-tree state reported honestly as `unknown_not_inspected` (`clean: null`, `plan_ready_for_future_review: false`), `.gitmodules` stat-only unchecked warning, zero `.git/index`/HEAD/branch/worktree side effects, zero file contents or filenames returned, `GET /api/workspace/inspect-and-plan` rejected (`404`) even with a JSON body, `POST` CSRF/Origin protection, and all external providers remaining disabled.
- Targeted handoffs preserve `[NEXUS HANDOFF ENVELOPE]`, SHA-256 hash, and multi-hop lineage chain.
- Least-privilege CLI command builders and output parsers (`shell=False`, no `--dangerously-skip-permissions`, no `bypassPermissions`, no `--yolo`, no `workspace-write`/`danger-full-access`) unit-tested directly without spawning subprocesses.
- Hard-disabled production execution verified with benign sentinel executables on a temporary `PATH`: CLI flags (`--enable-live-providers`, `--allow-unverified-tool-safety`, `--allow-provider`) rejected (`exit 2`), permissive `ExecutionPolicy` construction rejected and attribute-mutation bypass refused, direct `Adapter.invoke()` refused before spawning, and HTTP shared-prompt + assignment dispatch refused (`live_execution_hard_disabled` / `unsupported`) with zero sentinel markers created.
- External provider-readiness 5-check breakdown exposed on `/api/status` and `/api/providers` (`ready: false`, `live_invocation_allowed: false`, zero private account details).
- 6-provider genuine concurrent dispatch via `threading.Barrier(6)` (no 2-agent limit), fault/timeout isolation, SQLite durability across reopen, HTTP security controls, and `GET /api/conversations/{id}/context-preview`.
- Apple routing, stale rejection, sanitized helper I/O, failure handling, non-leakage, concurrency and build-boundary checks use injected offline fakes.
- `compileall` and `node --check nexus/static/app.js`.

### On-device smoke test

A synthetic assignment through NEXUS asked Apple’s on-device model for the digit representing 2 + 2. The attributed response was `4`. This exercised one real local provider.

### Unverified / Blocked
- **Live execution against real CLIs (`agy`, `claude`, `gemini`, `codex`):** None were found on the development PATH at the time of testing, and installations/credentials/live calls are out of scope.
- **Live tool/sandbox enforcement:** Actual OS sandbox backends (Seatbelt/nsjail/Landlock/Bubblewrap/Docker), user config overrides (`~/.gemini/antigravity-cli/settings.json`, `~/.gemini/policies/`, MCP configs), and exact JSON/JSONL output schemas cannot be verified offline.
- **Leading-dash `-p` prompt edge cases:** `codex` passes prompts over `stdin` (`-`); `agy`, `claude`, and `gemini` pass prompts via `-p <prompt>` with `shell=False` and remain unverified against live CLI parsers.
- **Consumer ChatGPT integration:** Blocked (no official documented headless CLI or local consumer API).
- **Interactive browser click-through:** Verified API, static asset delivery, CSP headers, and JS syntax offline; manual visual interaction in a live browser window was not automated.

## Concise Roadmap & Known Limitations

1. **Provider readiness verification (prerequisite before any live enablement):** Verify installation, auth/entitlement, **no-overage / zero-additional-spend guarantees**, exact output schemas, leading-dash prompt handling, and enforced tool/workspace confinement on user-approved environments before reintroducing any live execution gate.
2. **Future explicit opt-in worktree execution (not built yet):** Any future creation/cleanup of Git worktrees must remain a separate, explicitly confirmed write flow with clear rollback/cleanup controls, dirty-tree handling, and external OS/container sandboxing (since worktrees are not a security or confidentiality boundary).
3. **Per-provider context budgets & token-aware packing:** Currently bounds are character- and message-count-based (`max_context_messages`, `max_context_chars`, `max_context_message_chars`) because tokenizers are provider-specific and offline.
4. **Selective / pinned context controls:** Add optional user pinning or manual message checkboxes to exclude individual completed turns (or keep per-agent assignment history private across later turns) while keeping the default deterministic snapshot.
5. **Live streaming UI updates:** Replace 350ms event polling with chunked/incremental streaming once live CLI JSONL adapters are validated locally.
6. **Known limitation — no provider-native session resume yet:** Every dispatch is stateless at the CLI boundary and relies on NEXUS's durable, attributed context snapshot rather than opaque provider-side session state.
7. **Known limitation — cost accounting:** Real CLI cost remains `unknown` unless explicitly verified from a provider's structured output on a live run.
8. **Known limitation — working-tree status disabled:** Current `workspace.py` intentionally skips `git status` because repository-configured clean filters can execute arbitrary code and write files even when optional locks, fsmonitor, and hooks are disabled. Consequently, working-tree state is always reported as `unknown_not_inspected` (`clean: null`) and `plan_ready_for_future_review` is always `false`. It also does not inspect `.git/hooks` contents or repository trust and is strictly a planning aid, not an execution sandbox.
