"""Harness tests use fake process evidence and fake HTTP only."""

from dataclasses import replace
import io
import json
import unittest
from unittest.mock import Mock, patch

from tools import ollama_synthetic_check as harness


class HarnessTests(unittest.TestCase):
    def setUp(self):
        template = "synthetic artifact template"
        self.listener = harness.Listener(123, "synthetic start time", "1" * 64)
        self.pins = harness.Pins(
            "test-version", self.listener.runtime_digest, "2" * 64,
            harness.sha256(template.encode()),
            *(harness.sha256(prompt.encode()) for _, prompt, _ in harness.CASES),
        )
        self.inspect = Mock(return_value=self.listener)
        details = {"quantization_level": "Q4_K_M"}
        self.replies = {
            "/api/version": {"version": self.pins.version},
            "/api/tags": {"models": [{
                "name": "qwen3:4b", "model": "qwen3:4b", "digest": self.pins.manifest,
                "details": details.copy(),
            }]},
            "/api/show": {"template": template, "details": details.copy()},
        }
        self.answer = {
            "model": "qwen3:4b", "done": True, "done_reason": "stop", "thinking": "", "eval_count": 1,
        }
        self.request = Mock(side_effect=self.reply)
        self.spawn = self.enterContext(patch("subprocess.run", side_effect=AssertionError("real process")))
        self.socket = self.enterContext(patch("socket.socket", side_effect=AssertionError("real socket")))

    def reply(self, path, payload, timeout, cap):
        if path == "/api/generate":
            case = next(case for case in harness.CASES if case[1] == payload["prompt"])
            return json.dumps({"response": case[2], **self.answer}).encode()
        return json.dumps(self.replies[path]).encode()

    def test_runs_fixed_cases_only_after_pins_match(self):
        self.assertEqual(harness.check(self.pins, self.inspect, self.request), ["single", "history"])
        calls = self.request.call_args_list
        self.assertEqual([call.args[0] for call in calls], [
            "/api/version", "/api/tags", "/api/show", "/api/generate", "/api/generate",
        ])
        for call, (_, prompt, _) in zip(calls[3:], harness.CASES):
            self.assertEqual(call.args, ("/api/generate", {
                "model": "qwen3:4b", "raw": True, "stream": False, "think": False,
                "prompt": prompt, "options": {"temperature": 0, "num_predict": 32},
            }, 45, 32_768))
        self.assertTrue(harness.CASES[1][1].endswith("<|im_start|>assistant\n<think>\n\n</think>\n\n"))
        self.spawn.assert_not_called()
        self.socket.assert_not_called()

    def test_unmatched_reference_or_runtime_never_reaches_http(self):
        for pins in (replace(self.pins, single_render="0" * 64), replace(self.pins, runtime="0" * 64)):
            with self.assertRaises(harness.CheckFailed):
                harness.check(pins, self.inspect, self.request)
        self.request.assert_not_called()

    def test_listener_replacement_stops_before_next_request(self):
        self.inspect.side_effect = [self.listener, self.listener, replace(self.listener, started="different")]
        with self.assertRaisesRegex(harness.CheckFailed, "changed during"):
            harness.check(self.pins, self.inspect, self.request)
        self.request.assert_called_once_with("/api/version", None, 5, harness.METADATA_CAP)

    def test_wrong_manifest_template_or_quantization_never_generates(self):
        mismatches = [
            ("/api/tags", "models", []),
            ("/api/tags", "models", [{
                "name": "qwen3:4b", "model": "qwen3:4b", "digest": "0" * 64,
                "details": {"quantization_level": "Q4_K_M"},
            }]),
            ("/api/show", "template", "mismatched template"),
            ("/api/show", "details", {"quantization_level": "other"}),
        ]
        for endpoint, key, value in mismatches:
            with self.subTest(endpoint=endpoint, key=key):
                previous = self.replies[endpoint][key]
                self.replies[endpoint][key] = value
                self.request.reset_mock()
                with self.assertRaises(harness.CheckFailed):
                    harness.check(self.pins, self.inspect, self.request)
                self.assertNotIn("/api/generate", [call.args[0] for call in self.request.call_args_list])
                self.replies[endpoint][key] = previous

    def test_reasoning_token_limit_and_wrong_answer_all_fail(self):
        for change in [
            {"thinking": "fixture reasoning"},
            {"done_reason": "length", "eval_count": 32},
            {"eval_count": 33},
            {"response": "5"},
            {"response": "<think>fixture reasoning</think>4"},
        ]:
            with self.subTest(change=change):
                answer = self.answer.copy()
                self.answer.update(change)
                with self.assertRaisesRegex(harness.CheckFailed, "^single:"):
                    harness.check(self.pins, self.inspect, self.request)
                self.answer = answer

    def test_listener_probe_rejects_wrong_pid_and_wildcard_with_no_process(self):
        for listing in ("p999\nf3\nn127.0.0.1:15523\n", "p123\nf3\nn*:15523\n"):
            with self.subTest(listing=listing), patch.object(harness, "_system_output", return_value=listing) as run:
                with self.assertRaises(harness.CheckFailed):
                    harness.inspect_macos_listener(123)
                run.assert_called_once_with([
                    "/usr/sbin/lsof", "-nP", "-iTCP:15523", "-sTCP:LISTEN", "-Fpfn",
                ])
        self.spawn.assert_not_called()


class HttpEnvelopeTests(unittest.TestCase):
    def test_fixed_address_redirect_rejection_and_response_cap(self):
        from email.message import Message

        for status, advertised, response_bytes, should_read in [
            (200, None, b"{}", True),
            (302, None, b"", False),
            (200, 5, b"", False),
            (200, None, b"12345", True),
        ]:
            with self.subTest(status=status, advertised=advertised, data=response_bytes):
                response = Mock()
                response.__enter__ = Mock(return_value=response)
                response.__exit__ = Mock(return_value=False)
                response.status = status
                response.headers = Message()
                response.headers["Content-Type"] = "application/json"
                response.headers["Location"] = "https://unused.invalid/"
                response.getheader = response.headers.get
                response.length = advertised
                response.read.side_effect = io.BytesIO(response_bytes).read
                with patch.object(harness, "HTTPConnection") as factory, patch.object(harness.threading, "Timer"):
                    connection = factory.return_value
                    connection.getresponse.return_value = response
                    if response_bytes == b"{}":
                        self.assertEqual(harness.local_request("/api/version", None, 0.5, 4), b"{}")
                    else:
                        with self.assertRaises(harness.CheckFailed):
                            harness.local_request("/api/version", None, 0.5, 4)
                    factory.assert_called_once_with("127.0.0.1", 15523, timeout=0.5)
                    connection.request.assert_called_once()
                    connection.close.assert_called_once()
                    if should_read:
                        response.read.assert_called_once_with(5)
                    else:
                        response.read.assert_not_called()

    def test_arbitrary_prompt_and_model_management_cannot_open_connection(self):
        with patch.object(harness, "HTTPConnection") as factory:
            for path, payload in [
                ("/api/pull", {"model": "qwen3:4b"}),
                ("/api/generate", harness.generate_payload("not a fixed synthetic case")),
            ]:
                with self.assertRaises(harness.CheckFailed):
                    harness.local_request(path, payload, 1, 32)
            factory.assert_not_called()

    def test_socket_timeout_is_sanitized(self):
        with patch.object(harness, "HTTPConnection") as factory:
            factory.return_value.connect.side_effect = TimeoutError("private diagnostic")
            with self.assertRaisesRegex(harness.CheckFailed, "^Local HTTP request failed or timed out.$"):
                harness.local_request("/api/version", None, 0.5, 4)
            factory.return_value.close.assert_called_once()
