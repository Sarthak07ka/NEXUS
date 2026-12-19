"""Offline tests. The injected runner never executes the Swift helper."""

from dataclasses import replace
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import threading
import unittest
from unittest.mock import Mock, patch

from nexus.adapters import build_default_registry
from nexus.apple_local import _AppleLocalAdapter, MAX_INPUT_BYTES, MAX_OUTPUT_BYTES
from nexus.models import ExecutionPolicy, ProviderRequest, sha256_text
from nexus.orchestrator import DispatchError, NexusOrchestrator
from nexus.store import NexusStore, StaleAssignmentError
from nexus.testing.fake_adapters import TestOnlyFakeAdapter


class AppleLocalTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = NexusStore(Path(directory.name) / "test.db")
        self.addCleanup(self.store.close)
        self.helper = Path(directory.name) / "nexus-apple-local"
        self.runner = Mock(side_effect=self.respond)
        self.adapter = _AppleLocalAdapter(self.helper)
        self.enterContext(patch("nexus.apple_local.subprocess.run", self.runner))
        self.external_runner = Mock(side_effect=AssertionError("External CLI ran"))
        self.registry = build_default_registry(which=lambda _: "/synthetic/cli", runner=self.external_runner)
        self.assertIsNone(self.registry.get("apple-local"))
        self.registry.register(self.adapter)
        self.engine = NexusOrchestrator(
            store=self.store, registry=self.registry, policy=ExecutionPolicy(allow_test_adapters=True),
        )
        self.cid = self.store.create_conversation("synthetic")["id"]

    @staticmethod
    def respond(argv, **kwargs):
        return subprocess.CompletedProcess(argv, 0, b"" if argv[1] == "probe" else b"Synthetic reply")

    def submit(self, tasks, *, cid=None, preview=None, wait=True):
        cid = cid or self.cid
        preview = preview or self.engine.preview_assignments(cid, tasks)
        return self.engine.dispatch_assignments(
            conversation_id=cid,
            assignments=tasks,
            expected_context_fingerprint=preview["context_fingerprint"],
            expected_assignment_fingerprint=preview["assignment_fingerprint"],
            wait=wait,
        )

    def request(self, prompt="Synthetic prompt", timeout=120):
        return ProviderRequest(
            "request", self.cid, "run", prompt, timeout, kind="assignments",
            metadata={"assignment_fingerprint": "verified", "outgoing_prompt_sha256": sha256_text(prompt)},
        )

    def test_exact_preview_routes_concurrently_with_no_sibling_or_workspace_leakage(self):
        barrier = threading.Barrier(2, timeout=3)
        sibling = TestOnlyFakeAdapter("sibling", barrier=barrier)
        self.registry.register(sibling)

        def respond(argv, **kwargs):
            if argv[1] == "respond":
                barrier.wait()
            return self.respond(argv, **kwargs)

        self.runner.side_effect = respond
        prior = self.store.add_message(
            conversation_id=self.cid, role="user", sender_id="user", sender_name="You",
            content="Visible prior context é", metadata={"workspace": "HIDDEN_WORKSPACE"},
        )
        tasks = {"apple-local": "Local task π", "sibling": "SIBLING_ONLY", "codex": "CLI_ONLY"}
        preview = self.engine.preview_assignments(self.cid, tasks)
        expected = {item["provider_id"]: item["outgoing_prompt"] for item in preview["per_target"]}
        results = {r["provider_id"]: r for r in self.submit(tasks, preview=preview)["results"]}
        self.assertEqual(results["apple-local"]["status"], "completed")
        self.assertEqual(results["sibling"]["status"], "completed")
        self.assertEqual(results["codex"]["status"], "disabled_policy")
        self.external_runner.assert_not_called()
        self.assertIn(prior["content"], expected["apple-local"])
        self.assertEqual(sibling.calls[0].prompt, expected["sibling"])
        self.assertNotIn("Local task", sibling.calls[0].prompt)
        self.assertNotIn("SIBLING_ONLY", expected["apple-local"])
        self.assertNotIn("CLI_ONLY", expected["apple-local"])
        self.assertNotIn("HIDDEN_WORKSPACE", expected["apple-local"])
        self.runner.assert_any_call(
            [str(self.helper), "respond"], input=expected["apple-local"].encode(),
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, cwd="/", env={},
            shell=False, timeout=60, check=False,
        )

    def test_stale_preview_and_other_dispatch_modes_do_not_reach_helper(self):
        tasks = {"apple-local": "Synthetic task"}
        preview = self.engine.preview_assignments(self.cid, tasks)
        with self.assertRaises(StaleAssignmentError):
            self.submit({"apple-local": "Changed task"}, preview=preview)
        prior = self.store.add_message(
            conversation_id=self.cid, role="user", sender_id="user", sender_name="You",
            content="New history",
        )
        with self.assertRaises(StaleAssignmentError):
            self.submit(tasks, preview=preview)
        with self.assertRaisesRegex(DispatchError, "Per-Agent Assignments"):
            self.engine.dispatch_prompt(
                conversation_id=self.cid, prompt="Synthetic task", targets=["apple-local"],
                expected_context_fingerprint=self.engine.preview_context(self.cid)["context_fingerprint"],
            )
        with self.assertRaisesRegex(DispatchError, "Per-Agent Assignments"):
            self.engine.dispatch_handoff(
                conversation_id=self.cid, source_message_id=prior["id"], targets=["apple-local"],
            )
        self.runner.assert_not_called()
        self.assertEqual(self.store.list_runs(self.cid), [])
        self.assertEqual(len(self.store.list_messages(self.cid)), 1)

    def test_busy_request_never_reaches_helper_and_next_dispatch_can_run(self):
        started = threading.Event()
        release = threading.Event()

        def respond(argv, **kwargs):
            if argv[1] == "respond":
                started.set()
                if not release.wait(5):
                    raise RuntimeError("Test did not release first inference")
            return self.respond(argv, **kwargs)

        self.runner.side_effect = respond
        first = self.submit({"apple-local": "First conversation"}, wait=False)
        try:
            self.assertTrue(started.wait(3))
            other = self.store.create_conversation("second")["id"]
            busy = self.submit({"apple-local": "SECOND_ONLY"}, cid=other)["results"][0]
            self.assertEqual(busy["error_code"], "local_model_busy")
            responses = [call for call in self.runner.call_args_list if call.args[0][1] == "respond"]
            self.assertEqual(len(responses), 1)
            self.assertNotIn(b"SECOND_ONLY", responses[0].kwargs["input"])
        finally:
            release.set()
            self.engine.wait_for_idle()
        self.assertEqual(self.store.list_runs(self.cid)[0]["id"], first["run"]["id"])
        self.assertEqual(self.store.list_runs(self.cid)[0]["status"], "completed")
        self.assertEqual(self.submit({"apple-local": "Next assignment"})["results"][0]["status"], "completed")

    def test_failures_have_fixed_public_errors_and_release_inference_slot(self):
        cases = [
            (subprocess.TimeoutExpired("synthetic", 1, output=b"SECRET"), "timeout", "local_model_timeout"),
            (OSError("SECRET"), "unavailable", "local_helper_unavailable"),
            (subprocess.CompletedProcess([], 72, b"SECRET"), "unavailable", "local_model_unavailable"),
            (subprocess.CompletedProcess([], 67, b"SECRET"), "error", "local_generation_failed"),
            (subprocess.CompletedProcess([], 0, b" "), "error", "invalid_local_output"),
            (subprocess.CompletedProcess([], 0, b"\xff"), "error", "invalid_local_output"),
            (subprocess.CompletedProcess([], 0, b"S" * (MAX_OUTPUT_BYTES + 1)), "error", "invalid_local_output"),
        ]
        for outcome, status, code in cases:
            with self.subTest(code=code):
                self.runner.side_effect = [outcome]
                reply = self.adapter.invoke(self.request(timeout=1))
                self.assertEqual((reply.status, reply.error_code), (status, code))
                self.assertEqual(reply.content, "")
                self.assertNotIn("SECRET", reply.error_message)
                self.assertEqual(self.runner.call_args.kwargs["timeout"], 1)
        self.runner.side_effect = self.respond
        self.assertEqual(self.adapter.invoke(self.request()).status, "completed")

    def test_invalid_request_and_unavailable_probe_fail_closed(self):
        self.assertEqual(self.adapter.invoke(self.request("é" * MAX_INPUT_BYTES)).error_code, "local_input_limit")
        self.assertEqual(
            self.adapter.invoke(replace(self.request(), prompt="Changed")).error_code, "exact_assignment_required",
        )
        self.assertEqual(self.adapter.invoke(self.request(timeout=float("nan"))).error_code, "invalid_local_timeout")
        self.runner.assert_not_called()

        self.runner.side_effect = None
        self.runner.return_value = subprocess.CompletedProcess([], 71, b"")
        result = self.submit({"apple-local": "Never forwarded"})["results"][0]
        self.assertEqual(result["status"], "unavailable")
        self.assertIn("disabled", result["error_message"])
        self.runner.assert_called_once_with(
            [str(self.helper), "probe"], input=b"", stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, cwd="/", env={}, shell=False, timeout=2, check=False,
        )


class AppleBuildBoundaryTests(unittest.TestCase):
    def setUp(self):
        from nexus import apple_local

        directory = self.enterContext(TemporaryDirectory())
        self.root = Path(directory)
        self.marker = self.root / "sentinel-ran"
        self.sentinel = self.root / "nexus-apple-local"
        self.make_sentinel(self.sentinel)
        self.enterContext(patch.dict("os.environ", {
            "PATH": directory,
            "DEVELOPER_DIR": directory,
            "SDKROOT": directory,
            "NEXUS_APPLE_LOCAL_HELPER": str(self.sentinel),
        }))
        self.enterContext(patch.object(apple_local.sys, "platform", "darwin"))
        self.enterContext(patch.object(apple_local.platform, "machine", return_value="arm64"))
        self.toolchain = self.root / "system-tools-fixture"
        self.enterContext(patch.object(apple_local, "TOOLCHAIN", self.toolchain))
        self.compiler = self.toolchain / "usr/bin/swiftc"
        self.compiler.parent.mkdir(parents=True)
        self.make_sentinel(self.compiler)
        self.sdk = self.toolchain / "SDKs/MacOSX.sdk"
        self.sdk.mkdir(parents=True)

    def make_sentinel(self, path):
        path.write_text(f"#!/bin/sh\nprintf ran > '{self.marker}'\n")
        path.chmod(0o700)

    def test_cli_rejects_executable_path_override(self):
        from contextlib import redirect_stderr
        import io
        from nexus.__main__ import main

        with (
            patch("nexus.__main__.build_apple_local_adapter") as build,
            patch("nexus.__main__.create_server") as server,
            redirect_stderr(io.StringIO()),
            self.assertRaises(SystemExit) as error,
        ):
            main(["--enable-apple-local", "--apple-local-helper", str(self.sentinel)])
        self.assertEqual(error.exception.code, 2)
        build.assert_not_called()
        server.assert_not_called()
        self.assertFalse(self.marker.exists())

    def test_failed_build_cannot_run_partial_artifact_or_path_substitute(self):
        from contextlib import redirect_stderr
        import io
        from nexus.__main__ import main
        from nexus.apple_local import SWIFT_SOURCE

        build_dirs = []

        def fail_build(argv, **kwargs):
            self.assertEqual(argv[0], str(self.compiler))
            self.assertIn(str(SWIFT_SOURCE), argv)
            self.assertEqual(set(kwargs["env"]), {"PATH", "TMPDIR"})
            self.assertFalse(kwargs["shell"])
            build_dir = kwargs["cwd"]
            build_dirs.append(build_dir)
            self.assertEqual(build_dir.stat().st_mode & 0o777, 0o700)
            self.make_sentinel(Path(argv[-1]))
            raise subprocess.CalledProcessError(1, argv)

        self.make_sentinel(self.root / "swiftc")
        with (
            patch("nexus.apple_local.subprocess.run", side_effect=fail_build) as run,
            patch("nexus.__main__.create_server") as server,
            redirect_stderr(io.StringIO()) as stderr,
        ):
            self.assertEqual(main(["--enable-apple-local"]), 2)
        run.assert_called_once()
        server.assert_not_called()
        self.assertIn("did not build", stderr.getvalue())
        self.assertFalse(self.marker.exists())
        self.assertFalse(build_dirs[0].exists())

    def test_successful_build_directory_is_removed_on_context_exit(self):
        from nexus.apple_local import build_apple_local_adapter

        def build(argv, **kwargs):
            self.make_sentinel(Path(argv[-1]))

        with patch("nexus.apple_local.subprocess.run", side_effect=build) as run:
            with build_apple_local_adapter() as adapter:
                artifact = adapter._helper
                self.assertTrue(artifact.is_file())
            self.assertFalse(artifact.parent.exists())
        run.assert_called_once()
        self.assertFalse(self.marker.exists())
