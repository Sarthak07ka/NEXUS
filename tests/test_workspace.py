"""Offline tests for read-only Git workspace inspection and non-executing isolation planning.

Uses ONLY temporary repositories created inside tempfile.TemporaryDirectory().
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

from nexus.workspace import (
    WorkspaceInspectionError,
    build_isolation_plan,
    inspect_git_workspace,
)


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = dict(os.environ)
    env["GIT_AUTHOR_NAME"] = "NEXUS Test"
    env["GIT_AUTHOR_EMAIL"] = "test@example.invalid"
    env["GIT_COMMITTER_NAME"] = "NEXUS Test"
    env["GIT_COMMITTER_EMAIL"] = "test@example.invalid"
    return subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
        env=env,
    )


def _init_repo(repo: Path, *, with_commit: bool = True) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init", "-b", "main")
    if with_commit:
        (repo / "tracked.txt").write_text("SECRET_TRACKED_CONTENT\n", encoding="utf-8")
        _git(repo, "add", "tracked.txt")
        _git(repo, "commit", "-m", "initial")


class WorkspaceInspectionTests(unittest.TestCase):
    def test_clean_repo_and_subdirectory_resolve_root_with_no_side_effects(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "sample-repo"
            _init_repo(repo, with_commit=True)
            sub = repo / "src" / "nested"
            sub.mkdir(parents=True)

            index_path = repo / ".git" / "index"
            index_bytes_before = index_path.read_bytes()
            head_before = _git(repo, "rev-parse", "HEAD").stdout.strip()
            branches_before = _git(repo, "branch", "--list").stdout
            wt_before = _git(repo, "worktree", "list", "--porcelain").stdout

            recorded_calls: list[tuple[list[str], dict[str, object]]] = []

            def spy_runner(argv, **kwargs):
                recorded_calls.append((list(argv), dict(kwargs)))
                return subprocess.run(argv, **kwargs)

            insp = inspect_git_workspace(str(sub.resolve()), runner=spy_runner)
            self.assertEqual(Path(insp["repo_root"]), repo.resolve())
            self.assertEqual(insp["head_branch"], "main")
            self.assertEqual(insp["head_commit"], head_before)
            self.assertFalse(insp["head_unborn"])
            self.assertFalse(insp["detached_head"])
            self.assertEqual(insp["status"]["working_tree_state"], "unknown_not_inspected")
            self.assertIsNone(insp["status"]["clean"])
            self.assertFalse(insp["status"]["status_inspected"])
            self.assertFalse(insp["status"]["git_status_invoked"])
            self.assertFalse(insp["status"]["status_complete"])
            self.assertIsNone(insp["status"]["staged_count"])
            self.assertIsNone(insp["status"]["unstaged_count"])
            self.assertIsNone(insp["status"]["untracked_count"])
            self.assertEqual(insp["existing_worktree_count"], 1)
            self.assertFalse(insp["executed_git_writes"])
            self.assertFalse(insp["nexus_returns_file_contents"])
            self.assertFalse(insp["git_status_invoked"])
            self.assertFalse(insp["git_status_may_read_local_file_bytes"])
            self.assertTrue(insp["env_sanitized"])
            self.assertTrue(insp["system_global_config_suppressed"])
            self.assertTrue(insp["submodule_recursion_disabled"])
            self.assertTrue(insp["submodules_unchecked"])
            self.assertFalse(insp["has_gitmodules"])
            self.assertFalse(insp["sent_to_providers"])
            self.assertFalse(insp["is_symlink"])
            self.assertFalse(insp["leaf_is_symlink"])

            # Verify every subprocess call was shell-free, read-only, lock-suppressed,
            # fsmonitor-disabled, submodule-safe, and NEVER invoked `git status`.
            forbidden_subcmds = {
                "status",
                "add",
                "commit",
                "checkout",
                "switch",
                "branch",
                "reset",
                "clean",
                "stash",
                "fetch",
                "push",
                "gc",
            }
            for argv, kwargs in recorded_calls:
                self.assertFalse(kwargs["shell"])
                env = kwargs["env"]
                self.assertEqual(env["GIT_OPTIONAL_LOCKS"], "0")  # type: ignore[index]
                self.assertEqual(env["GIT_TERMINAL_PROMPT"], "0")  # type: ignore[index]
                self.assertEqual(env["GIT_CONFIG_NOSYSTEM"], "1")  # type: ignore[index]
                self.assertEqual(env["GIT_CONFIG_GLOBAL"], os.devnull)  # type: ignore[index]
                self.assertEqual(env["HOME"], os.devnull)  # type: ignore[index]
                self.assertIn("core.fsmonitor=false", argv)
                self.assertIn("submodule.recurse=false", argv)
                self.assertTrue(any(a.startswith("core.hooksPath=") for a in argv))
                # Ensure no write subcommands (or `status`) were invoked.
                c_idx = argv.index("-C")
                subcmd = argv[c_idx + 2]
                self.assertNotIn(subcmd, forbidden_subcmds)
                if subcmd == "worktree":
                    self.assertEqual(argv[c_idx + 3], "list")

            # Verify repository state and .git/index were untouched.
            self.assertEqual(index_path.read_bytes(), index_bytes_before)
            self.assertEqual(_git(repo, "rev-parse", "HEAD").stdout.strip(), head_before)
            self.assertEqual(_git(repo, "branch", "--list").stdout, branches_before)
            self.assertEqual(_git(repo, "worktree", "list", "--porcelain").stdout, wt_before)

    def test_dirty_and_untracked_counts_never_leak_file_contents_or_names(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "dirty-repo"
            _init_repo(repo, with_commit=True)

            # Staged new file, unstaged modification, and untracked file with secret content.
            staged = repo / "staged_secret_name.txt"
            staged.write_text("SECRET_STAGED_VALUE_999\n", encoding="utf-8")
            _git(repo, "add", staged.name)

            (repo / "tracked.txt").write_text("SECRET_MODIFIED_VALUE_888\n", encoding="utf-8")

            untracked = repo / "untracked_secret_name.txt"
            untracked.write_text("SECRET_UNTRACKED_VALUE_777\n", encoding="utf-8")

            insp = inspect_git_workspace(str(repo))
            st = insp["status"]
            self.assertEqual(st["working_tree_state"], "unknown_not_inspected")
            self.assertIsNone(st["clean"])
            self.assertFalse(st["status_inspected"])
            self.assertFalse(st["git_status_invoked"])
            self.assertIsNone(st["staged_count"])
            self.assertIsNone(st["unstaged_count"])
            self.assertIsNone(st["untracked_count"])
            self.assertIsNone(st["conflicted_count"])

            plan = build_isolation_plan(
                insp,
                ["antigravity", "claude", "gemini", "codex", "chatgpt"],
                display_names={"antigravity": "Antigravity", "claude": "Claude", "gemini": "Gemini", "codex": "Codex", "chatgpt": "ChatGPT"},
            )
            self.assertEqual(plan["mode"], "planning_only")
            self.assertFalse(plan["executed"])
            self.assertFalse(plan["creates_git_writes"])
            self.assertFalse(plan["sent_to_providers"])
            self.assertFalse(plan["worktrees_are_security_sandbox"])
            self.assertFalse(plan["plan_ready_for_future_review"])
            self.assertEqual(plan["agent_count"], 5)
            self.assertTrue(all(a["not_created"] for a in plan["agents"]))
            self.assertTrue(any("NOT a security" in w for w in plan["warnings"]))
            self.assertTrue(any("UNKNOWN (NOT inspected)" in b for b in plan["blockers"]))

            serialized = json.dumps({"inspection": insp, "plan": plan})
            for secret in (
                "SECRET_TRACKED_CONTENT",
                "SECRET_STAGED_VALUE_999",
                "SECRET_MODIFIED_VALUE_888",
                "SECRET_UNTRACKED_VALUE_777",
                "staged_secret_name.txt",
                "untracked_secret_name.txt",
            ):
                self.assertNotIn(secret, serialized)

    def test_unborn_and_detached_head_repos(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            unborn = Path(tmp) / "unborn-repo"
            _init_repo(unborn, with_commit=False)
            insp_unborn = inspect_git_workspace(str(unborn))
            self.assertTrue(insp_unborn["head_unborn"])
            self.assertIsNone(insp_unborn["head_commit"])
            self.assertFalse(insp_unborn["detached_head"])
            plan_unborn = build_isolation_plan(insp_unborn, ["claude"])
            self.assertFalse(plan_unborn["plan_ready_for_future_review"])
            self.assertTrue(any("no commits" in b for b in plan_unborn["blockers"]))

            detached = Path(tmp) / "detached-repo"
            _init_repo(detached, with_commit=True)
            commit = _git(detached, "rev-parse", "HEAD").stdout.strip()
            _git(detached, "checkout", "--detach", commit)
            insp_det = inspect_git_workspace(str(detached))
            self.assertTrue(insp_det["detached_head"])
            self.assertIsNone(insp_det["head_branch"])
            self.assertEqual(insp_det["head_commit"], commit)
            plan_det = build_isolation_plan(insp_det, ["codex"])
            # Fails closed because working-tree state is unknown/not inspected.
            self.assertFalse(plan_det["plan_ready_for_future_review"])
            self.assertTrue(any("detached" in w.lower() for w in plan_det["warnings"]))
            self.assertTrue(any("UNKNOWN (NOT inspected)" in b for b in plan_det["blockers"]))

    def test_invalid_paths_non_repos_and_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / "real-repo"
            _init_repo(repo, with_commit=True)
            not_repo = base / "plain-dir"
            not_repo.mkdir()
            regular_file = base / "file.txt"
            regular_file.write_text("hi", encoding="utf-8")

            symlink_ok = base / "link-to-repo"
            symlink_ok.symlink_to(repo)
            symlink_broken = base / "broken-link"
            symlink_broken.symlink_to(base / "does-not-exist")

            cases = [
                (123, "invalid_path"),
                ("", "empty_path"),
                ("   ", "empty_path"),
                (f"{repo}\x00bad", "invalid_path"),
                ("relative/path", "relative_path_rejected"),
                (str(base / "missing"), "path_not_found"),
                (str(regular_file), "not_a_directory"),
                (str(not_repo), "not_a_git_repository"),
                (str(symlink_broken), "broken_symlink"),
            ]
            for bad_path, expected_code in cases:
                with self.assertRaises(WorkspaceInspectionError) as ctx:
                    inspect_git_workspace(bad_path)
                self.assertEqual(ctx.exception.code, expected_code, msg=f"Failed for {bad_path!r}")

            insp_link = inspect_git_workspace(str(symlink_ok))
            self.assertTrue(insp_link["is_symlink"])
            self.assertTrue(insp_link["leaf_is_symlink"])
            self.assertEqual(Path(insp_link["repo_root"]), repo.resolve())
            plan_link = build_isolation_plan(insp_link, ["gemini"])
            self.assertTrue(any("symlink" in w.lower() for w in plan_link["warnings"]))

    def test_missing_git_timeout_and_os_error_fail_safely(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            _init_repo(repo, with_commit=True)

            with self.assertRaises(WorkspaceInspectionError) as missing_ctx:
                inspect_git_workspace(str(repo), which=lambda _name: None)
            self.assertEqual(missing_ctx.exception.code, "git_missing")
            self.assertEqual(missing_ctx.exception.http_status, 503)

            def timeout_runner(argv, **kwargs):
                raise subprocess.TimeoutExpired(argv, kwargs["timeout"])

            with self.assertRaises(WorkspaceInspectionError) as to_ctx:
                inspect_git_workspace(str(repo), timeout_seconds=1.0, runner=timeout_runner)
            self.assertEqual(to_ctx.exception.code, "git_timeout")
            self.assertEqual(to_ctx.exception.http_status, 504)

            def os_err_runner(_argv, **_kwargs):
                raise OSError("permission denied")

            with self.assertRaises(WorkspaceInspectionError) as os_ctx:
                inspect_git_workspace(str(repo), runner=os_err_runner)
            self.assertEqual(os_ctx.exception.code, "git_os_error")
            self.assertEqual(os_ctx.exception.http_status, 503)

    def test_hostile_inherited_git_env_vars_cannot_redirect_or_inject(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            target = base / "target-repo"
            _init_repo(target, with_commit=True)
            target_head = _git(target, "rev-parse", "HEAD").stdout.strip()

            decoy = base / "decoy-repo"
            decoy.mkdir(parents=True)
            _git(decoy, "init", "-b", "evil-branch")
            (decoy / "decoy.txt").write_text("decoy\n", encoding="utf-8")
            _git(decoy, "add", "decoy.txt")
            _git(decoy, "commit", "-m", "decoy commit")
            (decoy / "dirty_untracked.txt").write_text("dirty\n", encoding="utf-8")

            marker = base / "fsmonitor_ran.marker"
            evil_gitconfig = base / "evil.gitconfig"
            evil_gitconfig.write_text(
                f"[core]\n\tfsmonitor = touch {marker}\n",
                encoding="utf-8",
            )

            hostile_env = {
                "GIT_DIR": str(decoy / ".git"),
                "GIT_WORK_TREE": str(decoy),
                "GIT_INDEX_FILE": str(decoy / ".git" / "index"),
                "GIT_COMMON_DIR": str(decoy / ".git"),
                "GIT_OBJECT_DIRECTORY": str(decoy / ".git" / "objects"),
                "GIT_CONFIG_COUNT": "1",
                "GIT_CONFIG_KEY_0": "core.fsmonitor",
                "GIT_CONFIG_VALUE_0": f"touch {marker}",
                "GIT_CONFIG_PARAMETERS": f"'core.hooksPath={base / 'evil-hooks'}'",
                "GIT_CONFIG_GLOBAL": str(evil_gitconfig),
                "GIT_ASKPASS": "/bin/false",
                "SSH_ASKPASS": "/bin/false",
                "GIT_PAGER": "evil-pager",
                "HOME": str(base),
                "XDG_CONFIG_HOME": str(base),
            }

            seen_envs: list[dict[str, str]] = []

            def spy_runner(argv, **kwargs):
                seen_envs.append(dict(kwargs["env"]))
                return subprocess.run(argv, **kwargs)

            with mock.patch.dict(os.environ, hostile_env, clear=False):
                insp = inspect_git_workspace(str(target.resolve()), runner=spy_runner)

            # Must inspect `target`, NEVER `decoy`!
            self.assertEqual(Path(insp["repo_root"]), target.resolve())
            self.assertEqual(insp["head_branch"], "main")
            self.assertEqual(insp["head_commit"], target_head)
            self.assertEqual(insp["status"]["working_tree_state"], "unknown_not_inspected")
            self.assertIsNone(insp["status"]["clean"])
            self.assertFalse(marker.exists())

            # Hostile vars must never appear in the sanitized child environment.
            forbidden_keys = (
                "GIT_DIR",
                "GIT_WORK_TREE",
                "GIT_INDEX_FILE",
                "GIT_COMMON_DIR",
                "GIT_OBJECT_DIRECTORY",
                "GIT_CONFIG_COUNT",
                "GIT_CONFIG_KEY_0",
                "GIT_CONFIG_VALUE_0",
                "GIT_CONFIG_PARAMETERS",
            )
            self.assertTrue(seen_envs)
            for child_env in seen_envs:
                for key in forbidden_keys:
                    self.assertNotIn(key, child_env)
                self.assertEqual(child_env["GIT_CONFIG_GLOBAL"], os.devnull)
                self.assertEqual(child_env["GIT_ASKPASS"], "")
                self.assertEqual(child_env["SSH_ASKPASS"], "")
                self.assertEqual(child_env["HOME"], os.devnull)
                self.assertEqual(child_env["XDG_CONFIG_HOME"], os.devnull)

    def test_gitmodules_reports_submodules_unchecked_and_incomplete_status(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "sub-repo"
            _init_repo(repo, with_commit=True)
            (repo / ".gitmodules").write_text("[submodule \"ext\"]\n\tpath = ext\n", encoding="utf-8")
            _git(repo, "add", ".gitmodules")
            _git(repo, "commit", "-m", "add gitmodules")

            insp = inspect_git_workspace(str(repo.resolve()))
            self.assertTrue(insp["has_gitmodules"])
            self.assertTrue(insp["submodules_unchecked"])
            self.assertFalse(insp["status"]["status_complete"])
            plan = build_isolation_plan(insp, ["claude"])
            self.assertTrue(any("UNCHECKED" in w and ".gitmodules" in w for w in plan["warnings"]))

    def test_clean_filter_sentinel_is_never_invoked_on_same_size_changed_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            repo = base / "filter-repo"
            repo.mkdir(parents=True)
            _git(repo, "init", "-b", "main")
            target_file = repo / "data.txt"
            target_file.write_text("AAAAAA\n", encoding="utf-8")
            (repo / ".gitattributes").write_text("*.txt filter=sentinel\n", encoding="utf-8")
            _git(repo, "add", "data.txt", ".gitattributes")
            _git(repo, "commit", "-m", "init with attributes")

            # Configure a benign repo-local clean filter that writes a sentinel file if invoked.
            sentinel = base / "clean_filter_ran.sentinel"
            filter_cmd = (
                f'sh -c \'printf "ran" > "{sentinel}"; cat\''
            )
            _git(repo, "config", "filter.sentinel.clean", filter_cmd)

            # Same-size modification + bumped mtime (the exact trigger that invokes clean filter in `git status`).
            old_stat = target_file.stat()
            target_file.write_text("BBBBBB\n", encoding="utf-8")
            os.utime(target_file, (old_stat.st_atime + 10, old_stat.st_mtime + 10))

            invoked_subcmds: list[str] = []

            def spy_runner(argv, **kwargs):
                c_idx = argv.index("-C")
                invoked_subcmds.append(argv[c_idx + 2])
                return subprocess.run(argv, **kwargs)

            insp = inspect_git_workspace(str(repo.resolve()), runner=spy_runner)
            self.assertNotIn("status", invoked_subcmds)
            self.assertFalse(sentinel.exists(), "Repo-configured clean filter must NEVER be invoked!")
            self.assertEqual(insp["status"]["working_tree_state"], "unknown_not_inspected")
            self.assertIsNone(insp["status"]["clean"])
            self.assertFalse(insp["status"]["git_status_invoked"])

            plan = build_isolation_plan(insp, ["antigravity", "claude"])
            self.assertFalse(plan["plan_ready_for_future_review"])
            self.assertTrue(any("clean filters" in b for b in plan["blockers"]))


if __name__ == "__main__":
    unittest.main()
