"""Explicitly opt-in macOS smoke harness. Never imported by NEXUS production."""

from __future__ import annotations

import argparse
from collections.abc import Callable
import ctypes
from dataclasses import dataclass
import hashlib
from http.client import HTTPConnection, HTTPException
import json
from pathlib import Path
import re
import socket
import subprocess
import sys
import threading
import time

from nexus.ollama_candidate import (
    MAX_RESPONSE_BYTES, MODEL, OllamaContractError, _unique_fields, decode_answer,
)

HOST = "127.0.0.1"
PORT = 15523
METADATA_CAP = 131_072
QUANTIZATION = "Q4_K_M"
DIGEST = re.compile(r"[0-9a-f]{64}")


class CheckFailed(RuntimeError):
    """Fixed smoke-check diagnostic."""


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def turn(role: str, text: str) -> str:
    return f"<|im_start|>{role}\n{text}<|im_end|>\n"


# Candidate reference renders. The operator must independently render these
# cases using the pinned Qwen tokenizer/template, without running inference.
PREFILL = "<|im_start|>assistant\n<think>\n\n</think>\n\n"
CASES = (
    ("single", turn("user", "Reply with only the digit for 2 + 2.") + PREFILL, "4"),
    ("history", (
        turn("user", "Remember the word PEAR.")
        + turn("assistant", "PEAR")
        + turn("user", "Repeat the remembered word exactly, with no punctuation.")
        + PREFILL
    ), "PEAR"),
)


def generate_payload(prompt: str) -> dict:
    return {
        "model": MODEL, "prompt": prompt, "raw": True, "stream": False, "think": False,
        "options": {"temperature": 0, "num_predict": 32},
    }


@dataclass(frozen=True)
class Pins:
    version: str
    runtime: str
    manifest: str
    template: str
    single_render: str
    history_render: str


@dataclass(frozen=True)
class Listener:
    pid: int
    started: str
    runtime_digest: str


def check(pins: Pins, inspect: Callable[[], Listener], request: Callable[..., bytes]) -> list[str]:
    expected_renders = (pins.single_render, pins.history_render)
    if any(sha256(case[1].encode()) != digest for case, digest in zip(CASES, expected_renders)):
        raise CheckFailed("Candidate renders differ from the independent Qwen reference renders.")

    baseline = inspect()
    if baseline.runtime_digest != pins.runtime:
        raise CheckFailed("The observed executable does not match the pinned runtime digest.")

    def exchange(path: str, payload: dict | None, timeout: float, cap: int) -> bytes:
        if inspect() != baseline:
            raise CheckFailed("Listener evidence changed before a request.")
        body = request(path, payload, timeout, cap)
        if inspect() != baseline:
            raise CheckFailed("Listener evidence changed during a request.")
        if not body or len(body) > cap:
            raise CheckFailed("The response is empty or exceeds the byte cap.")
        return body

    def metadata(path: str, payload: dict | None = None) -> dict:
        raw = exchange(path, payload, 5, METADATA_CAP)
        try:
            value = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_fields)
        except (ValueError, RecursionError):
            raise CheckFailed("Invalid metadata response.") from None
        if not isinstance(value, dict):
            raise CheckFailed("Invalid metadata response.")
        return value

    if metadata("/api/version").get("version") != pins.version:
        raise CheckFailed("Runtime API version differs from the pin.")
    inventory = metadata("/api/tags").get("models")
    if not isinstance(inventory, list) or len(inventory) != 1 or not isinstance(inventory[0], dict):
        raise CheckFailed("The dedicated inventory must contain exactly the approved model.")
    model = inventory[0]
    digest = model.get("digest")
    details = model.get("details")
    if (
        model.get("name") != MODEL or model.get("model") != MODEL
        or not isinstance(digest, str) or digest.removeprefix("sha256:") != pins.manifest
        or not isinstance(details, dict) or details.get("quantization_level") != QUANTIZATION
    ):
        raise CheckFailed("Local model inventory differs from the model pin.")
    description = metadata("/api/show", {"model": MODEL})
    details = description.get("details")
    if not isinstance(details, dict) or details.get("quantization_level") != QUANTIZATION:
        raise CheckFailed("Reported model quantization differs from the approved test artifact.")
    template = description.get("template")
    if not isinstance(template, str):
        raise CheckFailed("Missing model template.")
    try:
        template_digest = sha256(template.encode("utf-8"))
    except UnicodeError:
        raise CheckFailed("Invalid model template encoding.") from None
    if template_digest != pins.template:
        raise CheckFailed("Reported Ollama model template differs from its pin.")

    passed = []
    for name, prompt, expected in CASES:
        raw = exchange("/api/generate", generate_payload(prompt), 45, MAX_RESPONSE_BYTES)
        try:
            answer = decode_answer(raw)
            response = json.loads(raw)
        except OllamaContractError:
            raise CheckFailed(f"{name}: unexpected Generate response envelope.") from None
        if type(response.get("eval_count")) is not int or not 0 < response["eval_count"] <= 32:
            raise CheckFailed(f"{name}: missing or out-of-range generated-token count.")
        if answer.strip() != expected:
            raise CheckFailed(f"{name}: final answer did not match the synthetic expectation.")
        passed.append(name)
    return passed


def _system_output(argv: list[str]) -> str:
    try:
        result = subprocess.run(
            argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, check=True,
            timeout=3, cwd="/", env={"LC_ALL": "C", "PATH": "/usr/bin:/bin"},
        )
    except (OSError, subprocess.SubprocessError):
        raise CheckFailed("Could not obtain required macOS listener evidence.") from None
    return result.stdout


def inspect_macos_listener(pid: int) -> Listener:
    listing = _system_output([
        "/usr/sbin/lsof", "-nP", f"-iTCP:{PORT}", "-sTCP:LISTEN", "-Fpfn",
    ]).splitlines()
    if (
        len(listing) != 3 or listing[0] != f"p{pid}"
        or not re.fullmatch(r"f[0-9]+", listing[1]) or listing[2] != f"n{HOST}:{PORT}"
    ):
        raise CheckFailed("Expected exactly one observed listener at the fixed IPv4 address and PID.")
    started = _system_output(["/bin/ps", "-p", str(pid), "-o", "lstart="]).strip()
    if not started:
        raise CheckFailed("Missing process start evidence.")
    proc = ctypes.CDLL("/usr/lib/libproc.dylib").proc_pidpath
    proc.argtypes = [ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32]
    proc.restype = ctypes.c_int
    buf = ctypes.create_string_buffer(4096)
    if proc(pid, buf, len(buf)) <= 0:
        raise CheckFailed("Could not resolve the listener executable.")
    path = Path(buf.value.decode(sys.getfilesystemencoding(), errors="surrogateescape"))
    if not path.is_absolute() or path.name != "ollama" or not path.is_file():
        raise CheckFailed("Listener executable is not the expected Ollama binary.")
    with path.open("rb") as executable:
        digest = hashlib.file_digest(executable, "sha256").hexdigest()
    return Listener(pid, started, digest)


def _abort_connection(sock: socket.socket) -> None:
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


def local_request(path: str, payload: dict | None, timeout: float, cap: int) -> bytes:
    """Direct fixed-address HTTP. No proxies, redirects, credentials, or retries."""
    allowed = (
        (path in ("/api/version", "/api/tags") and payload is None)
        or (path == "/api/show" and payload == {"model": MODEL})
        or (path == "/api/generate" and any(payload == generate_payload(case[1]) for case in CASES))
    )
    if not allowed:
        raise CheckFailed("Only the fixed metadata and synthetic requests are allowed.")
    connection = HTTPConnection(HOST, PORT, timeout=timeout)
    deadline = time.monotonic() + timeout
    timer = None
    try:
        connection.connect()
        remaining = deadline - time.monotonic()
        if remaining <= 0 or connection.sock is None:
            raise CheckFailed("Local HTTP deadline exceeded.")
        timer = threading.Timer(remaining, _abort_connection, args=(connection.sock,))
        timer.daemon = True
        timer.start()
        headers = {"Accept": "application/json", "Connection": "close"}
        body = None
        if payload is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        connection.request("GET" if body is None else "POST", path, body=body, headers=headers)
        with connection.getresponse() as response:
            if response.status != 200 or response.headers.get_content_type() != "application/json":
                raise CheckFailed("Unexpected local HTTP status or content type.")
            if response.getheader("Content-Encoding", "identity").lower() != "identity":
                raise CheckFailed("Encoded responses are not accepted.")
            lengths = response.headers.get_all("Content-Length", [])
            encodings = response.headers.get_all("Transfer-Encoding", [])
            if len(lengths) > 1 or (encodings and (lengths or encodings != ["chunked"])):
                raise CheckFailed("Ambiguous or unsupported HTTP response framing.")
            if lengths and response.length is None:
                raise CheckFailed("Invalid HTTP content length.")
            if response.length is not None and response.length > cap:
                raise CheckFailed("The advertised response exceeds the byte cap.")
            data = response.read(cap + 1)
            if time.monotonic() >= deadline:
                raise CheckFailed("Local HTTP deadline exceeded.")
            if len(data) > cap or (response.length is not None and response.length != 0):
                raise CheckFailed("Oversized or incomplete local HTTP response.")
            return data
    except (OSError, HTTPException):
        raise CheckFailed("Local HTTP request failed or timed out.") from None
    finally:
        if timer is not None:
            timer.cancel()
        connection.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--run-synthetic", action="store_true", required=True)
    parser.add_argument("--pid", type=int, required=True)
    parser.add_argument("--version", required=True)
    for pin in ("runtime", "manifest", "template", "single-render", "history-render"):
        parser.add_argument(f"--{pin}-sha256", required=True)
    args = parser.parse_args(argv)
    hashes = [getattr(args, f"{field}_sha256") for field in (
        "runtime", "manifest", "template", "single_render", "history_render",
    )]
    if args.pid <= 0 or not all(DIGEST.fullmatch(value) for value in hashes):
        parser.error("Supply a positive PID and lowercase 64-character SHA-256 pins.")
    if sys.platform != "darwin":
        parser.error("This listener evidence check supports macOS only.")
    try:
        passed = check(Pins(args.version, *hashes), lambda: inspect_macos_listener(args.pid), local_request)
    except (CheckFailed, OSError) as exc:
        print(f"Smoke check failed: {exc}" if isinstance(exc, CheckFailed) else "Could not read listener evidence.",
              file=sys.stderr)
        return 1
    print(f"Fixed synthetic cases passed: {', '.join(passed)}.")
    print("Endpoint ownership, full model input, egress isolation and model quality remain separate gates.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
