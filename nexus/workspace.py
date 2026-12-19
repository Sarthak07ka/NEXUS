"""Read-only, shell-free Git workspace inspection and non-executing isolation planning.

Strict safety & privacy guarantees:
- Explicit user-supplied absolute paths only; zero automatic filesystem discovery.
- Uses a minimal allowlisted environment (drops inherited GIT_*, HOME, XDG_CONFIG_HOME,
  askpass, and pager variables) so external environment variables cannot redirect
  inspection or inject config.
- Suppresses optional locks (GIT_OPTIONAL_LOCKS=0), system/global Git config,
  fsmonitor (core.fsmonitor=false), hooks (core.hooksPath=os.devnull), pager,
  terminal prompts, and submodule recursion (submodule.recurse=false).
- Fails closed on working-tree status: `git status` is NOT invoked in this milestone
  because repository-configured clean filters can execute arbitrary code and write
  files even with optional locks, fsmonitor, and hooks disabled. Working-tree state
  is always reported honestly as unknown / not inspected — never clean or ready.
- NEXUS never returns file contents or transmits workspace data to any provider.
- Never runs any Git write (no worktree add, branch, commit, checkout, clean, reset, etc.).
- Git worktrees are NOT a security, filesystem, or confidentiality sandbox; plans
  explicitly surface that warning.
"""

from __future__ import annotations

import os
from pathlib import Path
import re
import shutil
import subprocess
from typing import Any, Callable

DEFAULT_GIT_TIMEOUT_SECONDS = 5.0
MAX_PATH_LENGTH = 4096
MAX_DIAGNOSTIC_CHARS = 600

SAFE_SLUG_RE = re.compile(r"[^a-zA-Z0-9._-]+")

WORKING_TREE_NOT_INSPECTED_REASON = (
    "Working-tree state is UNKNOWN (NOT inspected). `git status` is intentionally "
    "disabled in this milestone because repository-configured clean filters can "
    "execute arbitrary code and write files even with optional locks, fsmonitor, "
    "and hooks disabled."
)

WORKTREE_SECURITY_WARNING = (
    "Git worktrees are NOT a security, filesystem, or confidentiality sandbox. "
    "All worktrees share the same .git object database, refs, config, and hooks, "
    "and any agent/process running in them operates with your full host user "
    "permissions unless isolated externally."
)

PLANNING_ONLY_NOTICE = (
    "PLANNING ONLY — NOT EXECUTED. Inspects only Git root, HEAD, bare/linked state, "
    "and worktree count using a sanitized environment. `git status` is disabled so "
    "working-tree state is UNKNOWN (never assumed clean or ready), because repo-configured "
    "clean filters can execute arbitrary code/writes. NEXUS returns no file contents, "
    "sends nothing to providers, and performs no Git writes."
)

SubprocessRunner = Callable[..., subprocess.CompletedProcess[bytes]]


class WorkspaceInspectionError(Exception):
    """Structured error raised when explicit workspace inspection fails safely."""

    def __init__(self, code: str, message: str, *, http_status: int = 400, details: dict[str, Any] | None = None) -> None:
        self.code = code
        self.message = message
        self.http_status = http_status
        self.details = details or {}
        super().__init__(message)


def _safe_git_env() -> dict[str, str]:
    """Build a minimal allowlisted environment free of inherited GIT_* or config overrides."""
    env: dict[str, str] = {}
    # Preserve only minimal executable search path (and Windows SYSTEMROOT if present).
    for key in ("PATH", "SYSTEMROOT", "WINDIR"):
        value = os.environ.get(key)
        if value:
            env[key] = value
    env["HOME"] = os.devnull
    env["XDG_CONFIG_HOME"] = os.devnull
    env["GIT_OPTIONAL_LOCKS"] = "0"
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_PAGER"] = "cat"
    env["PAGER"] = "cat"
    env["GIT_EDITOR"] = "true"
    env["GIT_ASKPASS"] = ""
    env["SSH_ASKPASS"] = ""
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_CONFIG_GLOBAL"] = os.devnull
    env["GIT_ATTR_NOSYSTEM"] = "1"
    env["LC_ALL"] = "C"
    return env


def _slugify(value: str, fallback: str = "item") -> str:
    cleaned = SAFE_SLUG_RE.sub("-", value.strip()).strip("-.")
    return cleaned[:48] if cleaned else fallback


def _run_readonly_git(
    git_bin: str,
    repo_cwd: str,
    args: tuple[str, ...],
    *,
    timeout_seconds: float,
    runner: SubprocessRunner,
) -> subprocess.CompletedProcess[bytes]:
    argv = [
        git_bin,
        "-c",
        "core.fsmonitor=false",
        "-c",
        f"core.hooksPath={os.devnull}",
        "-c",
        "core.pager=cat",
        "-c",
        "submodule.recurse=false",
        "-C",
        repo_cwd,
        *args,
    ]
    return runner(
        argv,
        capture_output=True,
        text=False,
        timeout=timeout_seconds,
        shell=False,
        check=False,
        env=_safe_git_env(),
    )


def _decode_trimmed(raw: bytes | None, limit: int = MAX_DIAGNOSTIC_CHARS) -> str:
    if not raw:
        return ""
    text = raw.decode("utf-8", errors="replace").strip()
    if len(text) > limit:
        return text[:limit] + "…"
    return text


def _count_worktrees(raw: bytes) -> int:
    count = 0
    for line in raw.decode("utf-8", errors="replace").splitlines():
        if line.startswith("worktree "):
            count += 1
    return count


def validate_explicit_directory_path(raw_path: Any) -> dict[str, Any]:
    """Validate an explicit user-supplied absolute directory path without scanning."""
    if not isinstance(raw_path, str):
        raise WorkspaceInspectionError("invalid_path", "Workspace path must be a string.", http_status=400)
    if "\x00" in raw_path:
        raise WorkspaceInspectionError("invalid_path", "Workspace path must not contain NUL bytes.", http_status=400)
    stripped = raw_path.strip()
    if not stripped:
        raise WorkspaceInspectionError(
            "empty_path",
            "Enter an explicit absolute directory path to inspect.",
            http_status=400,
        )
    if len(stripped) > MAX_PATH_LENGTH:
        raise WorkspaceInspectionError(
            "path_too_long",
            f"Workspace path exceeds maximum length ({MAX_PATH_LENGTH} characters).",
            http_status=400,
        )

    candidate = Path(stripped)
    if not candidate.is_absolute():
        raise WorkspaceInspectionError(
            "relative_path_rejected",
            "Workspace path must be absolute (relative paths are rejected to avoid implicit discovery).",
            http_status=400,
        )

    try:
        link_on_leaf = candidate.is_symlink()
        exists = candidate.exists()
    except OSError as exc:
        raise WorkspaceInspectionError(
            "path_access_error",
            f"Unable to inspect path: {exc}",
            http_status=422,
        ) from exc

    if not exists:
        code = "broken_symlink" if link_on_leaf else "path_not_found"
        msg = "Symlink target does not exist." if link_on_leaf else "Specified workspace path does not exist."
        raise WorkspaceInspectionError(code, msg, http_status=404)

    try:
        resolved = os.path.realpath(str(candidate))
        is_dir = os.path.isdir(resolved)
    except OSError as exc:
        raise WorkspaceInspectionError(
            "path_access_error",
            f"Unable to resolve path: {exc}",
            http_status=422,
        ) from exc

    if not is_dir:
        raise WorkspaceInspectionError(
            "not_a_directory",
            "Specified workspace path is not a directory.",
            http_status=400,
        )

    norm_input = os.path.normpath(str(candidate))
    return {
        "input_path": stripped,
        "resolved_path": resolved,
        "is_symlink": bool(link_on_leaf or norm_input != resolved),
        "leaf_is_symlink": link_on_leaf,
    }


def inspect_git_workspace(
    raw_path: Any,
    *,
    timeout_seconds: float = DEFAULT_GIT_TIMEOUT_SECONDS,
    which: Callable[[str], str | None] = shutil.which,
    runner: SubprocessRunner = subprocess.run,
) -> dict[str, Any]:
    """Perform bounded, read-only, shell-free Git metadata inspection on one explicit path."""
    path_info = validate_explicit_directory_path(raw_path)
    resolved_dir = path_info["resolved_path"]

    git_bin = which("git")
    if not git_bin:
        raise WorkspaceInspectionError(
            "git_missing",
            "Git executable was not found on PATH.",
            http_status=503,
            details={"path_info": path_info},
        )

    effective_timeout = max(0.5, min(float(timeout_seconds), 15.0))

    def _exec(args: tuple[str, ...]) -> subprocess.CompletedProcess[bytes]:
        try:
            return _run_readonly_git(
                git_bin,
                resolved_dir,
                args,
                timeout_seconds=effective_timeout,
                runner=runner,
            )
        except subprocess.TimeoutExpired as exc:
            raise WorkspaceInspectionError(
                "git_timeout",
                f"Read-only Git command timed out after {effective_timeout:.1f}s.",
                http_status=504,
                details={"path_info": path_info},
            ) from exc
        except OSError as exc:
            raise WorkspaceInspectionError(
                "git_os_error",
                f"Failed to run Git: {exc}",
                http_status=503,
                details={"path_info": path_info},
            ) from exc

    # 1. Check bare repository flag safely first.
    bare_proc = _exec(("rev-parse", "--is-bare-repository"))
    if bare_proc.returncode != 0:
        err = _decode_trimmed(bare_proc.stderr) or _decode_trimmed(bare_proc.stdout)
        raise WorkspaceInspectionError(
            "not_a_git_repository",
            f"Directory is not a Git repository: {err or 'rev-parse failed.'}",
            http_status=422,
            details={"path_info": path_info},
        )
    is_bare = _decode_trimmed(bare_proc.stdout).lower() == "true"

    # 2. Resolve repository root (or git-dir if bare).
    if is_bare:
        root_proc = _exec(("rev-parse", "--absolute-git-dir"))
        repo_root = os.path.realpath(_decode_trimmed(root_proc.stdout)) if root_proc.returncode == 0 else resolved_dir
    else:
        root_proc = _exec(("rev-parse", "--show-toplevel"))
        if root_proc.returncode != 0:
            err = _decode_trimmed(root_proc.stderr)
            raise WorkspaceInspectionError(
                "not_a_git_repository",
                f"Unable to resolve Git repository root: {err or 'rev-parse failed.'}",
                http_status=422,
                details={"path_info": path_info},
            )
        repo_root = os.path.realpath(_decode_trimmed(root_proc.stdout))

    # 3. Inspect HEAD commit and branch (handles unborn/empty repo and detached HEAD cleanly).
    head_proc = _exec(("rev-parse", "--verify", "HEAD"))
    head_unborn = head_proc.returncode != 0
    head_commit = None if head_unborn else _decode_trimmed(head_proc.stdout)
    head_short = head_commit[:12] if head_commit else None

    sym_proc = _exec(("symbolic-ref", "--quiet", "--short", "HEAD"))
    if sym_proc.returncode == 0:
        head_branch = _decode_trimmed(sym_proc.stdout) or None
        detached_head = False
    else:
        head_branch = None
        detached_head = not head_unborn

    # 4. Fail closed: do NOT invoke `git status` in this milestone because
    # repository-configured clean filters can run arbitrary code and write files
    # even with optional locks, fsmonitor, and hooks disabled.
    # Stat-only check for `.gitmodules` (does NOT open or read its contents).
    has_gitmodules = False
    if not is_bare:
        try:
            has_gitmodules = (Path(repo_root) / ".gitmodules").exists()
        except OSError:
            has_gitmodules = False

    status_summary: dict[str, Any] = {
        "working_tree_state": "unknown_not_inspected",
        "status_inspected": False,
        "status_complete": False,
        "git_status_invoked": False,
        "clean": None,
        "staged_count": None,
        "unstaged_count": None,
        "untracked_count": None,
        "conflicted_count": None,
        "total_changed_count": None,
        "counts_truncated": False,
        "submodules_unchecked": True,
        "has_gitmodules": has_gitmodules,
        "not_applicable_bare": is_bare,
        "reason": WORKING_TREE_NOT_INSPECTED_REASON,
        "scope_note": WORKING_TREE_NOT_INSPECTED_REASON,
    }

    # 5. Read-only worktree count and linked-worktree detection (no sibling paths returned).
    wt_proc = _exec(("worktree", "list", "--porcelain"))
    existing_worktree_count = _count_worktrees(wt_proc.stdout or b"") if wt_proc.returncode == 0 else None

    git_dir_proc = _exec(("rev-parse", "--absolute-git-dir"))
    common_dir_proc = _exec(("rev-parse", "--git-common-dir"))
    is_linked_worktree = False
    if git_dir_proc.returncode == 0 and common_dir_proc.returncode == 0:
        gd = os.path.realpath(_decode_trimmed(git_dir_proc.stdout))
        cd_raw = _decode_trimmed(common_dir_proc.stdout)
        cd = os.path.realpath(cd_raw if os.path.isabs(cd_raw) else os.path.join(resolved_dir, cd_raw))
        is_linked_worktree = gd != cd

    return {
        "mode": "read_only_inspection",
        "executed_git_writes": False,
        "nexus_returns_file_contents": False,
        "git_status_invoked": False,
        "git_status_may_read_local_file_bytes": False,
        "sent_to_providers": False,
        "env_sanitized": True,
        "system_global_config_suppressed": True,
        "submodules_unchecked": True,
        "has_gitmodules": has_gitmodules,
        "input_path": path_info["input_path"],
        "resolved_path": resolved_dir,
        "is_symlink": path_info["is_symlink"],
        "leaf_is_symlink": path_info["leaf_is_symlink"],
        "repo_root": repo_root,
        "repo_name": Path(repo_root).name or "repo",
        "is_bare": is_bare,
        "is_linked_worktree": is_linked_worktree,
        "head_commit": head_commit,
        "head_short": head_short,
        "head_branch": head_branch,
        "head_unborn": head_unborn,
        "detached_head": detached_head,
        "status": status_summary,
        "existing_worktree_count": existing_worktree_count,
        "optional_locks_suppressed": True,
        "fsmonitor_disabled": True,
        "hooks_disabled": True,
        "submodule_recursion_disabled": True,
        "security_warning": WORKTREE_SECURITY_WARNING,
        "planning_notice": PLANNING_ONLY_NOTICE,
    }


def build_isolation_plan(
    inspection: dict[str, Any],
    agent_ids: list[str],
    *,
    display_names: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Build a pure, non-executing per-agent Git worktree isolation plan from inspection metadata."""
    repo_slug = _slugify(inspection.get("repo_name") or "repo", fallback="repo")
    base_ref = inspection.get("head_short") or ("unborn" if inspection.get("head_unborn") else "unknown")
    is_bare = bool(inspection.get("is_bare"))
    head_unborn = bool(inspection.get("head_unborn"))
    detached = bool(inspection.get("detached_head"))
    status = inspection.get("status") or {}
    status_inspected = bool(status.get("status_inspected", False))

    warnings: list[str] = [WORKTREE_SECURITY_WARNING]
    blockers: list[str] = []

    if is_bare:
        blockers.append("Repository is bare; standard working-tree inspection is not applicable.")
    if head_unborn:
        blockers.append("Repository has no commits (unborn HEAD); creating a Git worktree requires at least one commit.")
    if not status_inspected:
        blockers.append(WORKING_TREE_NOT_INSPECTED_REASON)
    if detached:
        warnings.append(
            f"HEAD is detached at {inspection.get('head_short') or 'unknown'}; future plan targets commit hash rather than a branch."
        )
    if inspection.get("is_symlink"):
        warnings.append(
            f"Input path involved a symlink; resolved to {inspection['resolved_path']}."
        )
    if status.get("has_gitmodules"):
        warnings.append(
            "Repository contains `.gitmodules`; submodule working trees and commit changes are UNCHECKED "
            "(`submodule.recurse=false`)."
        )
    elif status.get("submodules_unchecked"):
        warnings.append(
            "Submodules are unchecked (`submodule.recurse=false`); ignored files are also not inspected."
        )

    plan_ready = status_inspected and len(blockers) == 0 and len(agent_ids) > 0
    agents_plan: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw_id in agent_ids:
        if raw_id in seen:
            continue
        seen.add(raw_id)
        agent_slug = _slugify(raw_id, fallback="agent")
        display_name = (display_names or {}).get(raw_id, raw_id)
        proposed_branch = f"nexus/plan/{agent_slug}/{base_ref}"
        proposed_dir_label = f"<sibling-dir>/.nexus-worktrees/{repo_slug}-{agent_slug}"
        agents_plan.append(
            {
                "provider_id": raw_id,
                "provider_name": display_name,
                "status": "planned_only_not_created",
                "not_created": True,
                "proposed_branch": proposed_branch,
                "proposed_worktree_label": proposed_dir_label,
                "base_ref": base_ref,
                "conceptual_steps": [
                    f"Would create a separate branch '{proposed_branch}' from {base_ref} (NOT executed).",
                    f"Would attach a separate working directory at '{proposed_dir_label}' sharing this repository's .git metadata (NOT executed).",
                    "Would still require external OS/container isolation for true filesystem or confidentiality sandboxing.",
                ],
            }
        )

    return {
        "mode": "planning_only",
        "executed": False,
        "creates_git_writes": False,
        "sent_to_providers": False,
        "worktrees_are_security_sandbox": False,
        "plan_ready_for_future_review": plan_ready,
        "agent_count": len(agents_plan),
        "blockers": blockers,
        "warnings": warnings,
        "planning_notice": PLANNING_ONLY_NOTICE,
        "security_warning": WORKTREE_SECURITY_WARNING,
        "agents": agents_plan,
    }
