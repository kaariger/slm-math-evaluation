"""R-02: run-owned outputs are checked against the in-memory runtime key.

Every key here is a harmless synthetic value. Servers, processes and sockets
are fakes or the existing offline runner-harness stubs; nothing is launched.
"""

from __future__ import annotations

from contextlib import ExitStack, redirect_stderr
import hashlib
import io
import itertools
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from slm_math_evaluation import cli, data, plan_runner, run_store, runner, runtime
from slm_math_evaluation.run_store import load_run

try:
    from . import test_plan_runner as harness
except ImportError:  # Collected by `unittest discover -s tests`.
    import test_plan_runner as harness


ROOT = Path(__file__).parents[1]
KEY = "SYNTHETIC-KEY-0000-" + "Q" * 24


def _lines(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_bytes().splitlines()]


def _key_bytes_anywhere(root: Path, key: str) -> list[str]:
    needle = key.encode()
    return [str(path.relative_to(root)) for path in sorted(root.rglob("*"))
            if path.is_file() and not path.is_symlink() and needle in path.read_bytes()]


def _assert_nothing_identifies(case: unittest.TestCase, content: bytes, key: str, root: Path) -> None:
    case.assertNotIn(key.encode(), content)
    case.assertNotIn(hashlib.sha256(key.encode()).hexdigest().encode(), content)
    case.assertNotIn(str(root).encode(), content)


class ScanTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)

    def write(self, name: str, content: bytes) -> Path:
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return path

    def test_clean_binary_and_large_files(self) -> None:
        binary = self.write("run/model.bin", bytes(range(256)) * 64 + b"\x00" * 1024)
        large = self.write("run/items.jsonl", b"{\"raw_output\":\"synthetic\"}\n" * 150_000)
        self.assertGreater(large.stat().st_size, 3 * runtime.KEY_CHECK_CHUNK)
        result = runtime.scan_for_key(KEY, self.root, [binary, large])
        self.assertEqual(result["outcome"], "clean")
        self.assertEqual(result["scope"], ["run/model.bin", "run/items.jsonl"])

    def test_match_in_a_binary_file_after_the_first_chunk(self) -> None:
        content = b"\x00\xff" * (runtime.KEY_CHECK_CHUNK + 17) + KEY.encode() + b"\x00" * 9
        path = self.write("run/server.log", content)
        result = runtime.scan_for_key(KEY, self.root, [path])
        self.assertEqual((result["outcome"], result["matched"]), ("match", ["run/server.log"]))

    def test_a_match_spanning_read_boundaries_is_found(self) -> None:
        for chunk in (1, 2, 7, 16, len(KEY) - 1, len(KEY), len(KEY) + 1):
            for offset in range(0, 2 * chunk + 3):
                with self.subTest(chunk=chunk, offset=offset):
                    path = self.write("run/run.json", b"x" * offset + KEY.encode() + b"tail")
                    result = runtime.scan_for_key(KEY, self.root, [path], chunk_size=chunk)
                    self.assertEqual(result["outcome"], "match")

    def test_a_partial_key_is_not_a_match(self) -> None:
        path = self.write("run/run.json", b"head " + KEY[:-1].encode())
        self.assertEqual(runtime.scan_for_key(KEY, self.root, [path], chunk_size=5)["outcome"],
                         "clean")

    def test_missing_unreadable_changed_and_open_scopes_are_incomplete(self) -> None:
        present = self.write("run/run.json", b"{}")
        missing = self.root / "run" / "items.jsonl"
        self.assertEqual(runtime.scan_for_key(KEY, self.root, [present], [missing])["outcome"],
                         "clean")  # An absent optional file is not expected.
        result = runtime.scan_for_key(KEY, self.root, [present, missing])
        self.assertEqual((result["outcome"], result["missing"]), ("incomplete", ["run/items.jsonl"]))
        directory = self.root / "run" / "subset.json"
        directory.mkdir()
        link = self.root / "run" / "manifest.json"
        link.symlink_to(present)
        for path in (directory, link):
            with self.subTest(path.name):
                result = runtime.scan_for_key(KEY, self.root, [path])
                self.assertEqual(result["outcome"], "incomplete")
                self.assertEqual(result["unreadable"], [f"run/{path.name}"])
        result = runtime.scan_for_key(KEY, self.root, [present], open_scopes=["server"])
        self.assertEqual(result["outcome"], "incomplete")
        original = runtime._scan_descriptor

        def growing(descriptor, needle, chunk_size):
            with present.open("ab") as stream:
                stream.write(b"appended while it was being read")
            return original(descriptor, needle, chunk_size)

        with patch.object(runtime, "_scan_descriptor", growing):
            result = runtime.scan_for_key(KEY, self.root, [present])
        self.assertEqual((result["outcome"], result["unreadable"]), ("incomplete", ["run/run.json"]))

    @unittest.skipIf(os.geteuid() == 0, "root reads any mode")
    def test_an_unreadable_file_is_incomplete(self) -> None:
        path = self.write("run/run.json", b"{}")
        path.chmod(0)
        self.addCleanup(path.chmod, 0o600)
        result = runtime.scan_for_key(KEY, self.root, [path])
        self.assertEqual((result["outcome"], result["unreadable"]), ("incomplete", ["run/run.json"]))

    def test_redaction_spans_boundaries_and_keeps_every_other_byte(self) -> None:
        needle = KEY.encode()
        content = b"A" * 5 + needle + b"\x00B" + needle + needle + b"tail" + needle[:-1]
        expected = content.replace(needle, runtime.REDACTED)
        for chunk in (1, 3, 7, len(needle), 1 << 20):
            with self.subTest(chunk=chunk):
                path = self.write("run/server.log", content)
                runtime._redact_file(path, needle, chunk)
                self.assertEqual(path.read_bytes(), expected)

    def test_a_match_redacts_only_logs_and_holds_protected_bytes(self) -> None:
        log = self.write("_runner/plan/server.log", b"line " + KEY.encode() + b"\n")
        plan = self.write("_runner/plan/plan.yaml", b"plan " + KEY.encode())
        artifact = self.write("run-1/items.jsonl", b"\x00" + KEY.encode())
        clean = self.write("run-1/run.json", b"{}")
        protected = {path: path.read_bytes() for path in (plan, artifact, clean)}
        entry = runtime.key_check(KEY, self.root, self.root / "run-1", [artifact, clean, plan], [log],
                                  logs={log}, chunk_size=4, context="run", attempt=1)
        self.assertEqual(entry["outcome"], "match")
        self.assertEqual(entry["redacted"], ["_runner/plan/server.log"])
        self.assertEqual(sorted(entry["held"]), ["_runner/plan/plan.yaml", "run-1/items.jsonl"])
        self.assertEqual(entry["hold_directories"], ["_runner/plan", "run-1"])
        self.assertEqual(log.read_bytes(), b"line [redacted]\n")
        for path, content in protected.items():  # Protected evidence keeps every byte.
            self.assertEqual(path.read_bytes(), content)
        for directory in (self.root / "run-1", self.root / "_runner/plan"):
            self.assertEqual(run_store.held(directory), ["match"])
            hold = (directory / run_store.HOLD_FILE).read_bytes()
            _assert_nothing_identifies(self, hold, KEY, self.root)
        record = (self.root / "run-1" / runtime.KEY_CHECK_FILE).read_bytes()
        _assert_nothing_identifies(self, record, KEY, self.root)
        self.assertEqual(_key_bytes_anywhere(self.root, KEY),
                         ["_runner/plan/plan.yaml", "run-1/items.jsonl"])  # Held, never consumed.
        self.assertEqual(str(runtime.key_check_failure(entry)).count(KEY), 0)
        self.assertEqual(runtime.key_check_failure(entry).code, 4)

    def test_an_incomplete_check_holds_and_a_clean_one_does_not(self) -> None:
        present = self.write("run-1/run.json", b"{}")
        clean = runtime.key_check(KEY, self.root, self.root / "run-1", [present])
        self.assertEqual((clean["outcome"], clean["hold_directories"]), ("clean", []))
        self.assertIsNone(run_store.held(self.root / "run-1"))
        entry = runtime.key_check(KEY, self.root, self.root / "run-1",
                                  [present, self.root / "run-1/items.jsonl"])
        self.assertEqual(entry["outcome"], "incomplete")
        self.assertEqual(run_store.held(self.root / "run-1"), ["incomplete"])
        self.assertIn("incomplete", str(runtime.key_check_failure(entry)))
        self.assertIn("match", str(runtime.key_check_failure({"outcome": "match"})))

    def test_no_key_means_nothing_to_check(self) -> None:
        with self.assertRaises(ValueError):
            runtime.scan_for_key("", self.root, [])


class _FakeProcess:
    def __init__(self, *_args, **_kwargs) -> None:
        self.stopped = False

    def poll(self):
        return 0 if self.stopped else None

    def terminate(self) -> None:
        self.stopped = True

    kill = terminate

    def wait(self, timeout=None):
        return 0


class VerificationKeyCheckTests(unittest.TestCase):
    """verify-artifact and verify-runtime check the record they wrote (stub server)."""

    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        model = self.root / "cache" / "models" / "fixture.gguf"
        model.parent.mkdir(parents=True)
        model.write_bytes(b"synthetic model")
        protocol = json.loads((ROOT / "configs/protocols/protocol.yaml").read_text())
        protocol["model"]["artifact"]["sha256"] = hashlib.sha256(model.read_bytes()).hexdigest()
        self.protocol_path = self.root / "protocol.yaml"
        self.protocol_path.write_text(json.dumps(protocol))
        self.directory = (self.root / "runs" / "_verification"
                          / hashlib.sha256(self.protocol_path.read_bytes()).hexdigest())
        self.processes: list[_FakeProcess] = []
        self.version_children = 0
        self.listing = b'{"data":[{"id":"qwen3-8b"}]}'

        def popen(*args, **kwargs):
            self.processes.append(_FakeProcess())
            return self.processes[-1]

        def request(_port, method, path, key=None, payload=None, **_kwargs):
            if path == "/health":
                return 200, b"{}"
            if path == "/v1/models":
                return 200, self.listing
            raise AssertionError(path)

        stack = ExitStack()
        self.addCleanup(stack.close)
        for target, name, value in (
                (runtime, "pinned_paths", lambda _p: (self.root / "server", model)),
                (runtime.subprocess, "run", self.version_child),
                (runtime.subprocess, "Popen", popen),
                (runtime.socket, "socket", harness._FakeSocket),
                (runtime.secrets, "token_urlsafe", lambda _n: KEY),
                (runtime, "request", request),
                (runtime, "_fixture_checks", lambda *_a: self.checks)):
            stack.enter_context(patch.object(target, name, value))
        stack.enter_context(patch.dict(os.environ, {"SLM_EVAL_RUNS": str(self.root / "runs"),
                                                    "SLM_EVAL_CACHE": str(self.root / "cache")}))
        self.checks = {"raw_capture_fidelity": {"match": True}, "parameter_equivalence": {"match": True}}

    def version_child(self, *args, **_kwargs):
        self.version_children += 1
        return subprocess.CompletedProcess(args, 0, stdout=runtime.COMMIT, stderr="")

    def launches(self) -> int:
        """Children of any kind: the --version child and each server."""
        return self.version_children + len(self.processes)

    def record(self, name: str = "artifact-verification.json") -> Path:
        return self.directory / name

    def location(self, name: str = "artifact-verification.json") -> str:
        return f"_verification/{self.directory.name}/{name}"

    def admit(self, name: str = "artifact-verification.json", legacy_allowed: bool = True) -> bytes:
        return runtime.admitted_verification_bytes(
            self.directory, name, runner.VERIFICATION_CONTEXTS[name], legacy_allowed=legacy_allowed)

    def assert_refused(self, code: int, text: str, call, *args, **kwargs):
        with self.assertRaises((data.DataError, runtime.RuntimeErrorWithCode)) as refused:
            call(*args, **kwargs)
        self.assertEqual(refused.exception.code, code, str(refused.exception))
        self.assertIn(text, str(refused.exception))
        self.assertNotIn(KEY, str(refused.exception))
        return refused.exception

    def closures(self) -> list[dict]:
        return [e for e in _lines(self.directory / runtime.KEY_CHECK_FILE) if e["state"] == "closed"]

    def test_a_clean_record_is_bound_to_the_exact_bytes_checked_and_admitted(self) -> None:
        output = runtime.verify_artifact(self.protocol_path)
        content = output.read_bytes()
        self.assertEqual(json.loads(content)["verification_version"], runtime.VERIFICATION_VERSION)
        opened, closed = _lines(self.directory / runtime.KEY_CHECK_FILE)
        self.assertEqual((opened["state"], opened["context"]), ("open", "verify-artifact"))
        self.assertEqual((closed["invocation"], closed["context"], closed["outcome"], closed["final"],
                          closed["attempt_status"], closed["key_check_version"]),
                         (opened["invocation"], "verify-artifact", "clean", True, "passed",
                          runtime.KEY_CHECK_VERSION))
        self.assertEqual(closed["scope"], [self.location()])
        self.assertEqual((closed["record"], closed["record_sha256"]),
                         (self.location(), hashlib.sha256(content).hexdigest()))
        self.assertEqual(self.admit(), content)  # The admitted bytes are the checked bytes.
        self.assertTrue(self.processes[-1].stopped)
        self.assertEqual(sorted(p.name for p in self.directory.iterdir()),
                         [runtime.VERIFICATION_LOCK, "artifact-verification.json",
                          runtime.KEY_CHECK_FILE])  # No partial file or hold is left behind.
        guard = runtime.VerificationGuard(self.directory, "verify-artifact")  # Lock released.
        guard.release()

    def test_a_match_holds_the_intact_record_and_admission_fails_closed(self) -> None:
        self.checks = {"raw_capture_fidelity": {"match": True, "synthetic": KEY},
                       "parameter_equivalence": {"match": True}}
        self.assert_refused(4, "match", runtime.verify_artifact, self.protocol_path)
        self.assertIn(KEY.encode(), self.record().read_bytes())  # Bytes intact, under the hold.
        entry, = self.closures()
        self.assertEqual((entry["outcome"], entry["held"]), ("match", [self.location()]))
        self.assertNotIn("record_sha256", entry)  # Only a clean closure is bound.
        self.assertEqual(run_store.held(self.directory), ["match"])
        self.assert_refused(4, "evidence hold", self.admit)
        self.assertEqual(_key_bytes_anywhere(self.root, KEY),
                         [f"runs/{self.location()}"])
        self.assertTrue(self.processes[-1].stopped)  # Cleanup still ran.

    def test_the_original_failure_stays_recorded_when_the_check_also_fails(self) -> None:
        self.listing = b'{"data":[{"id":"other"}]}'  # The listing check fails first.
        with self.assertRaises(runtime.RuntimeErrorWithCode) as caught:
            runtime.verify_artifact(self.protocol_path)
        self.assertIn("model listing", str(caught.exception))  # The check itself was clean.
        entry, = self.closures()
        self.assertEqual((entry["outcome"], entry["attempt_status"]), ("clean", "failed"))
        with patch.object(runtime, "COMMIT", runtime.COMMIT + KEY):  # The record now holds it.
            with self.assertRaises(runtime.RuntimeErrorWithCode) as caught:
                runtime.verify_artifact(self.protocol_path)
        self.assertEqual(caught.exception.code, 4)
        self.assertIn("model listing", str(caught.exception.__context__))
        last = self.closures()[-1]
        self.assertEqual((last["outcome"], last["attempt_status"]), ("match", "failed"))
        self.assertEqual(run_store.held(self.directory), ["match"])
        self.assertTrue(all(process.stopped for process in self.processes))

    def test_verify_runtime_checks_its_record(self) -> None:
        def request(_port, method, path, key=None, payload=None, **_kwargs):
            # No routes are probed; the keyed properties body is not JSON.
            return 200, (b"not json" if path == "/props" else b"{}")

        with patch.object(runtime, "ROUTES", ()), patch.object(runtime, "WEB_UI_PATHS", ()), \
                patch.object(runtime, "request", request):
            with self.assertRaises(ValueError):
                runtime.verify_runtime(self.protocol_path)
        entry, = self.closures()
        self.assertEqual((entry["context"], entry["outcome"], entry["attempt_status"]),
                         ("verify-runtime", "clean", "failed"))
        self.assertEqual(entry["scope"], [f"_verification/{self.directory.name}/runtime-verification.json"])

    def test_an_unclosed_invocation_is_recorded_held_and_stops_before_launch(self) -> None:
        # As after kill -9 between the record write and its closure: the check never ran.
        with patch.object(runtime, "key_check", lambda *_a, **_k: {"outcome": "clean"}):
            runtime.verify_artifact(self.protocol_path)
        opened, = _lines(self.directory / runtime.KEY_CHECK_FILE)
        protected = self.record().read_bytes()
        self.assert_refused(4, "no key-check closure", self.admit)
        launches = self.launches()
        for command in (runtime.verify_artifact, runtime.verify_runtime):
            with self.subTest(command=command.__name__):
                if command is runtime.verify_artifact:
                    self.assert_refused(4, "never closed", command, self.protocol_path)
                else:  # The hold placed by the first refusal now stops every later one.
                    self.assert_refused(4, "evidence hold", command, self.protocol_path)
                self.assertEqual(self.launches(), launches)  # No child of any kind.
                self.assertEqual(self.record().read_bytes(), protected)  # Not overwritten.
                self.assertFalse(self.record("runtime-verification.json").exists())
        receipts = _lines(self.directory / runtime.KEY_CHECK_FILE)
        self.assertEqual([e["state"] for e in receipts], ["open", "closed"])  # No new open.
        closure = receipts[-1]
        self.assertEqual((closure["invocation"], closure["outcome"], closure["reason"],
                          closure["scope"]),
                         (opened["invocation"], "incomplete", "invocation_ended_without_key_check", []))
        self.assertEqual(run_store.held(self.directory), ["incomplete"])
        self.assert_refused(4, "evidence hold", self.admit)
        _assert_nothing_identifies(self, (self.directory / runtime.KEY_CHECK_FILE).read_bytes(),
                                   KEY, self.root)

    def test_an_existing_hold_stops_both_commands_before_launch_or_overwrite(self) -> None:
        runtime.verify_artifact(self.protocol_path)
        protected = self.record().read_bytes()
        receipts = (self.directory / runtime.KEY_CHECK_FILE).read_bytes()
        run_store.place_hold(self.directory, {"outcome": "match", "locations": []})
        launches = self.launches()
        for command in (runtime.verify_artifact, runtime.verify_runtime):
            with self.subTest(command=command.__name__):
                self.assert_refused(4, "evidence hold", command, self.protocol_path)
        self.assertEqual(self.launches(), launches)
        self.assertEqual(self.record().read_bytes(), protected)
        self.assertEqual((self.directory / runtime.KEY_CHECK_FILE).read_bytes(), receipts)
        self.assertFalse(self.record("runtime-verification.json").exists())
        # The hold takes precedence over the otherwise eligible, correctly bound record.
        self.assert_refused(4, "evidence hold", self.admit)

    def test_a_concurrent_verification_keeps_ownership_of_its_records(self) -> None:
        owner = runtime.VerificationGuard(self.directory, "verify-runtime")
        invocation = owner.open()  # A live invocation, between its launch and closure.
        before = (self.directory / runtime.KEY_CHECK_FILE).read_bytes()
        for command in (runtime.verify_artifact, runtime.verify_runtime):
            with self.subTest(command=command.__name__):
                self.assert_refused(3, "in progress", command, self.protocol_path)
        self.assertEqual(self.launches(), 0)
        self.assertEqual((self.directory / runtime.KEY_CHECK_FILE).read_bytes(), before)
        self.assertIsNone(run_store.held(self.directory))  # Its unclosed receipt is its own.
        self.record("runtime-verification.json").write_bytes(b"{}")
        self.assert_refused(3, "in progress", self.admit, "runtime-verification.json")
        hold = self.directory / run_store.HOLD_FILE  # A hold outranks the live owner.
        run_store.place_hold(self.directory, {"outcome": "match", "locations": []})
        self.assert_refused(4, "evidence hold", self.admit, "runtime-verification.json")
        hold.unlink()
        owner.release()  # Its owner ended without a closure: now it is unclosed.
        self.assert_refused(4, "no key-check closure", self.admit, "runtime-verification.json")
        self.assert_refused(4, "never closed", runtime.verify_artifact, self.protocol_path)
        self.assertEqual(_lines(self.directory / runtime.KEY_CHECK_FILE)[-1]["invocation"],
                         invocation)

    def test_changed_record_bytes_are_never_admitted_or_copied(self) -> None:
        protocol = json.loads(self.protocol_path.read_text())
        runtime.verify_artifact(self.protocol_path)
        original = self.record().read_bytes()
        for changed in (original + b" ", original.replace(b'"passed"', b'"failed"'),
                        json.dumps(json.loads(original)).encode()):  # Same JSON, other bytes.
            with self.subTest(changed=changed[:40]):
                self.record().write_bytes(changed)
                self.assert_refused(4, "differ from the bytes", self.admit)
                with patch.object(runner, "VERIFICATION_CONTEXTS",
                                  {"artifact-verification.json": "verify-artifact"}):
                    self.assert_refused(4, "differ from the bytes", runner._verification_copies,
                                        self.directory.name, protocol)
        self.record().write_bytes(original)
        self.assertEqual(self.admit(), original)

    def test_a_record_that_does_not_read_back_as_written_is_incomplete(self) -> None:
        written = runtime.write_record

        def tampered(path, content):
            written(path, content + b"\n")  # Other bytes than the producer serialised.

        with patch.object(runtime, "write_record", tampered):
            self.assert_refused(4, "incomplete", runtime.verify_artifact, self.protocol_path)
        entry, = self.closures()
        self.assertEqual((entry["outcome"], entry["unreadable"]), ("incomplete", [self.location()]))
        self.assertNotIn("record_sha256", entry)
        self.assertEqual(run_store.held(self.directory), ["incomplete"])

    def test_bindings_missing_incomplete_or_matched_stop_with_distinct_exit_4(self) -> None:
        self.directory.mkdir(parents=True)
        content = json.dumps({"verification_version": runtime.VERIFICATION_VERSION}).encode()
        self.record().write_bytes(content)
        self.assert_refused(4, "no key-check receipt", self.admit)
        digest = hashlib.sha256(content).hexdigest()
        for closure, text in (({"outcome": "clean"}, "not bound"),
                              ({"outcome": "clean", "record": self.location()}, "not bound"),
                              ({"outcome": "clean", "record": "_verification/other/x.json",
                                "record_sha256": digest}, "differ from the bytes"),
                              ({"outcome": "incomplete"}, "was incomplete"),
                              ({"outcome": "match"}, "found a match"),
                              ({"outcome": "clean", "record": self.location(),
                                "record_sha256": digest}, None)):
            with self.subTest(closure=closure):
                invocation = secrets_token()
                runtime._append_receipt(self.directory, {"state": "open", "invocation": invocation,
                                                         "context": "verify-artifact"})
                runtime._append_receipt(self.directory, {"state": "closed", "context": "verify-artifact",
                                                         "invocation": invocation, **closure})
                if text is None:
                    self.assertEqual(self.admit(), content)
                else:
                    self.assert_refused(4, text, self.admit)

    def test_legacy_records_keep_their_original_admission_by_discriminator(self) -> None:
        protocol = json.loads(self.protocol_path.read_text())
        protocol_sha = self.directory.name
        self.directory.mkdir(parents=True)

        def write(version):
            document = {"protocol_sha256": protocol_sha, "status": "passed", "runtime_build": "b10412",
                        "model_artifact_sha256": protocol["model"]["artifact"]["sha256"],
                        "contract_version": "v0.6"}
            if version is not None:
                document["verification_version"] = version
            for name in runner.VERIFICATION_CONTEXTS:
                self.record(name).write_text(json.dumps(document))

        write(runtime.LEGACY_VERIFICATION_VERSION)  # Approved, pre-receipt evidence.
        copies = runner._verification_copies(protocol_sha, protocol)
        self.assertEqual(copies, {name: self.record(name).read_bytes()
                                  for name in runner.VERIFICATION_CONTEXTS})
        # Its original validation rules still apply.
        broken = json.loads(self.record().read_bytes())
        self.record().write_text(json.dumps({**broken, "status": "failed"}))
        self.assert_refused(2, "identity/status", runner._verification_copies, protocol_sha, protocol)
        write(runtime.LEGACY_VERIFICATION_VERSION)
        # Converted targets need exact bound receipts under the separate evidence ruling.
        self.assert_refused(4, "predates exact-byte receipts", self.admit, legacy_allowed=False)
        with patch.object(runtime, "conversion_record_required", lambda _p: True):
            self.assert_refused(4, "predates exact-byte receipts", runner._verification_copies,
                                protocol_sha, protocol)
        # A missing receipt alone never makes a record legacy.
        for version in (None, runtime.VERIFICATION_VERSION, "3"):
            with self.subTest(version=version):
                write(version)
                self.assert_refused(4, "no key-check receipt", runner._verification_copies,
                                    protocol_sha, protocol)
        # A legacy-versioned record with a receipt-era invocation needs its binding.
        write(runtime.LEGACY_VERIFICATION_VERSION)
        guard = runtime.VerificationGuard(self.directory, "verify-runtime")
        invocation = guard.open()
        guard.release()
        runtime._append_receipt(self.directory, {"state": "closed", "invocation": invocation,
                                                 "context": "verify-runtime", "outcome": "clean"})
        self.assert_refused(4, "not bound", self.admit, "runtime-verification.json")
        self.assertEqual(self.admit("artifact-verification.json"),
                         self.record().read_bytes())  # Its own context has no receipt.
        # An existing hold takes precedence over legacy eligibility.
        run_store.place_hold(self.directory, {"outcome": "incomplete", "locations": []})
        self.assert_refused(4, "evidence hold", self.admit)

    def test_a_symlinked_or_missing_record_is_not_admitted(self) -> None:
        self.directory.mkdir(parents=True)
        self.assert_refused(3, "missing", self.admit)
        target = self.root / "elsewhere.json"
        target.write_text(json.dumps({"verification_version": runtime.LEGACY_VERIFICATION_VERSION}))
        self.record().symlink_to(target)
        self.assert_refused(3, "missing", self.admit)

    def test_r01_refusal_still_writes_nothing_before_the_guard(self) -> None:
        with patch.object(runtime, "verify_conversion_record",
                          side_effect=runtime.RuntimeErrorWithCode("synthetic R-01 refusal", 3)):
            for command in (runtime.verify_artifact, runtime.verify_runtime):
                with self.subTest(command=command.__name__):
                    self.assert_refused(3, "synthetic R-01", command, self.protocol_path)
        self.assertFalse((self.root / "runs").exists())
        self.assertEqual(self.launches(), 0)


def secrets_token() -> str:
    return os.urandom(8).hex()


class RunKeyCheckTests(harness.RunnerHarnessCase):
    """Direct and plan-managed runs on the existing offline runner harness."""

    def setUp(self) -> None:
        super().setUp()
        counter = itertools.count(1)
        self.keys: list[str] = []

        def synthetic_key(_n: int) -> str:
            self.keys.append(f"SYNTHETIC-KEY-{next(counter):04d}-" + "Q" * 24)
            return self.keys[-1]

        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch.object(runner.secrets, "token_urlsafe", synthetic_key))
        stack.enter_context(patch.object(plan_runner, "Clock", lambda: self.h.clock))
        stack.enter_context(patch.object(runner, "CRASH_EXIT_WAIT_S", 0.05))
        self.stderr = io.StringIO()
        stack.enter_context(redirect_stderr(self.stderr))
        self.checked_keys: list[str] = []
        real_check = runtime.key_check

        def recording_check(key, *args, **kwargs):
            self.checked_keys.append(key)
            return real_check(key, *args, **kwargs)

        stack.enter_context(patch.object(runtime, "key_check", recording_check))

    @property
    def runs(self) -> Path:
        return self.root / "runs"

    def run_id(self) -> str:
        return next(p.name for p in self.runs.iterdir() if not p.name.startswith("_"))

    def checks(self) -> list[dict]:
        return _lines(self.runs / self.run_id() / runtime.KEY_CHECK_FILE)

    def direct_run(self) -> str:
        return runner.start(self.h.repo / harness.PROTOCOL, self.h.repo / plan_runner.MANIFEST,
                            "smoke", 1, 0)

    def assert_no_key_on_disk(self) -> None:
        self.assertTrue(self.keys)
        for key in self.keys:
            self.assertEqual(_key_bytes_anywhere(self.root, key), [])
        for entry_file in self.runs.rglob(runtime.KEY_CHECK_FILE):
            for key in self.keys:
                _assert_nothing_identifies(self, entry_file.read_bytes(), key, self.root)

    def leak_into_output(self):
        """The fake server echoes its key into a generation: an artifact, not a log."""
        real = runner.runtime.request

        def request(port, method, path, key, payload=None, **kwargs):
            status, body = real(port, method, path, key, payload, **kwargs)
            if path == "/v1/chat/completions":
                body = body.replace(b"work", b"work " + key.encode())
            return status, body
        return patch.object(runner.runtime, "request", request)

    def test_a_clean_direct_run_checks_its_own_outputs(self) -> None:
        run_id = self.direct_run()
        entry, = self.checks()
        self.assertEqual((entry["context"], entry["outcome"], entry["final"], entry["attempt"],
                          entry["attempt_status"]), ("run", "clean", True, 1, "completed"))
        self.assertEqual(sorted(entry["scope"]), sorted(
            f"{run_id}/{name}" for name in ("protocol.yaml", "manifest.json", "run.json", "items.jsonl",
                                            "runtime-verification.json", "artifact-verification.json")))
        self.assertEqual(self.checked_keys, self.keys)
        self.assert_no_key_on_disk()

    def test_a_plan_run_also_checks_runner_state(self) -> None:
        h = self.h
        self.start(h.steps("smoke"))
        self.assertEqual(h.status()["state"], "completed")
        entry, = self.checks()
        state = f"_runner/{h.status()['plan_sha256']}"
        for name in ("status.json", "plan.yaml", "authorization.json", "attempts.log.jsonl",
                     "server.log"):
            self.assertIn(f"{state}/{name}", entry["scope"])
        self.assertEqual((entry["context"], entry["outcome"]), ("plan-run", "clean"))
        self.assert_no_key_on_disk()

    def test_each_key_is_checked_before_it_is_rotated(self) -> None:
        h = self.h
        h.behaviors[(h.ids[1], 0)] = "crash"
        self.start(h.steps("smoke"))
        self.assertEqual(h.status()["state"], "completed")
        first, second = self.checks()
        self.assertEqual([(e["instance"], e["final"], e["outcome"]) for e in (first, second)],
                         [(1, False, "clean"), (2, True, "clean")])
        server_keys = [server.environment["LLAMA_API_KEY"] for server in h.servers]
        self.assertEqual(self.checked_keys, server_keys)
        self.assertEqual(len(set(server_keys)), 2)

    def test_a_match_in_a_run_artifact_is_held_and_every_reader_fails_closed(self) -> None:
        with self.leak_into_output():
            code = cli.main(["run", "--protocol", str(self.h.repo / harness.PROTOCOL),
                             "--manifest", str(self.h.repo / plan_runner.MANIFEST),
                             "--tier", "smoke"])
        self.assertEqual(code, 4)
        run_id = self.run_id()
        run_dir = self.runs / run_id
        self.assertTrue((run_dir / "items.jsonl").is_file())  # Intact, not renamed or redacted.
        metadata = data.read_json(run_dir / "run.json")
        self.assertEqual((metadata["status"], metadata["attempts"][-1]["status"]),
                         ("stopped", "completed"))
        entry, = self.checks()
        self.assertEqual((entry["outcome"], entry["held"], entry["attempt_status"]),
                         ("match", [f"{run_id}/items.jsonl"], "completed"))
        self.assertEqual(run_store.held(run_dir), ["match"])
        for arguments in (["rescore", "--run", run_id], ["report", "--run", run_id],
                          ["run", "--resume", run_id],
                          ["sensitivity", "--base", run_id, "--variant", run_id,
                           "--out", str(self.root / "sensitivity.json")]):
            with self.subTest(arguments[0]):
                self.assertEqual(cli.main(arguments), 4)
        self.assertFalse((run_dir / "rescore.json").exists())
        self.assertFalse((self.root / "sensitivity.json").exists())
        for key in self.keys:
            self.assertNotIn(key, self.stderr.getvalue() + self.output.getvalue())
        self.assertFalse([server for server in self.h.servers if server.alive])
        self.assertEqual(_key_bytes_anywhere(self.root, self.keys[0]), [f"runs/{run_id}/items.jsonl"])

    def test_protected_runner_records_keep_their_bytes_under_a_hold(self) -> None:
        h = self.h
        real = runner.runtime.request
        state_holder: dict = {}

        def request(port, method, path, key, payload=None, **kwargs):
            if path == "/v1/chat/completions" and "state" not in state_holder:
                state = state_holder["state"] = h.state()
                # A synthetic fault: the key reaches a chained attempt-log line.
                with state.locked():
                    state.append(h.clock, 1, "synthetic_fault", {"value": key})
                state_holder["plan"] = state.plan_path.read_bytes()
                state_holder["authorization"] = state.authorization_path.read_bytes()
                state_holder["log"] = state.log_path.read_bytes()
            return real(port, method, path, key, payload, **kwargs)

        with patch.object(runner.runtime, "request", request):
            self.start(h.steps("smoke"))
        state = state_holder["state"]
        status = h.status()
        self.assertEqual((status["state"], status["last_event"]["detail"]["exit_code"], status["starts"]),
                         ("stopped", 4, 1))
        # §13.3: the stored copies are byte-identical and the chain is only appended to.
        self.assertEqual(state.plan_path.read_bytes(), state_holder["plan"])
        self.assertEqual(state.authorization_path.read_bytes(), state_holder["authorization"])
        self.assertTrue(state.log_path.read_bytes().startswith(state_holder["log"]))
        self.assertEqual(state.verify_chain(), state.head())
        self.assertIn("stopped", [entry["event"] for entry in h.log()])  # Accounting kept.
        entry, = self.checks()
        location = f"_runner/{status['plan_sha256']}"
        self.assertEqual((entry["outcome"], entry["held"], entry["redacted"]),
                         ("match", [f"{location}/attempts.log.jsonl"], []))
        self.assertEqual(sorted(entry["hold_directories"]), sorted([location, self.run_id()]))
        self.assertEqual(run_store.held(state.directory), ["match"])
        # Required readers fail closed; the read-only status view reports the hold.
        self.assert_exit(3, self.resume)  # A stopped plan is never resumable.
        crashed = dict(state.status(), state="interrupted")  # As if it crashed instead.
        data.write_json(state.status_path, crashed)
        self.assert_exit(4, self.resume)
        data.write_json(state.status_path, dict(crashed, state="stopped"))
        self.assertEqual(plan_runner.status_report()["evidence_hold"], ["match"])
        plan, authorization = h.plan(h.steps("smoke"), attempts=2)
        self.assert_exit(4, plan_runner.start, plan, authorization, h.deps(), harness._sync_launch)

    def test_a_server_log_match_at_rotation_stops_before_a_new_key(self) -> None:
        h = self.h
        h.leak_key = True
        h.behaviors[(h.ids[1], 0)] = "crash"
        self.start(h.steps("smoke"))
        status = h.status()
        self.assertEqual((status["state"], status["last_event"]["detail"]["exit_code"]),
                         ("stopped", 4))
        self.assertEqual(len(h.servers), 1)  # No second key was issued to a server.
        entry, = self.checks()
        self.assertEqual((entry["instance"], entry["final"], entry["outcome"]), (1, False, "match"))
        self.assertEqual(entry["redacted"], [f"_runner/{status['plan_sha256']}/server.log"])
        self.assertIn(b"[redacted]", h.state().server_log.read_bytes())
        self.assertFalse(h.sleep_lock.held)
        self.assert_no_key_on_disk()

    def test_a_pause_with_a_match_stops_and_keeps_the_paused_attempt(self) -> None:
        h = self.h
        h.leak_key = True
        h.behaviors[(h.ids[1], 0)] = "pause_now"
        self.start(h.steps("smoke"))
        status = h.status()
        self.assertEqual((status["state"], status["last_event"]["detail"]["exit_code"]),
                         ("stopped", 4))
        metadata = data.read_json(self.runs / self.run_id() / "run.json")
        self.assertEqual((metadata["status"], metadata["attempts"][-1]["status"]), ("stopped", "paused"))
        self.assertEqual(run_store.held(self.runs / self.run_id()), ["match"])
        entry, = self.checks()
        self.assertEqual((entry["outcome"], entry["attempt_status"]), ("match", "paused"))
        self.assertFalse([server for server in h.servers if server.alive])
        self.assertFalse(h.sleep_lock.held)
        self.assert_no_key_on_disk()

    def test_a_controlled_interrupt_is_checked_and_still_propagates(self) -> None:
        h = self.h
        h.behaviors[(h.ids[1], 0)] = "keyboard_interrupt"
        with self.assertRaises(KeyboardInterrupt):
            self.direct_run()
        entry, = self.checks()
        self.assertEqual((entry["outcome"], entry["attempt_status"], entry["final"]),
                         ("clean", "interrupted", True))
        self.assertEqual(load_run(self.run_id()).metadata["status"], "interrupted")

    def test_a_missing_owned_output_is_incomplete_and_stops(self) -> None:
        real = runner.runtime.request

        def request(port, method, path, key, payload=None, **kwargs):
            if path == "/v1/chat/completions":
                (self.runs / self.run_id() / "artifact-verification.json").unlink(missing_ok=True)
            return real(port, method, path, key, payload, **kwargs)

        with patch.object(runner.runtime, "request", request):
            with self.assertRaises(runtime.RuntimeErrorWithCode) as caught:
                self.direct_run()
        self.assertEqual(caught.exception.code, 4)
        entry, = self.checks()
        self.assertEqual((entry["outcome"], entry["missing"]),
                         ("incomplete", [f"{self.run_id()}/artifact-verification.json"]))
        self.assertEqual(data.read_json(self.runs / self.run_id() / "run.json")["status"], "stopped")

    def test_a_server_still_holding_its_log_is_an_open_scope(self) -> None:
        h = self.h
        with patch.object(harness.FakeServer, "terminate", lambda server: server.stopped.set()), \
                patch.object(harness.FakeServer, "kill", lambda server: server.stopped.set()):
            self.start(h.steps("smoke"))
        self.assertEqual((h.status()["state"], h.status()["last_event"]["detail"]["exit_code"]),
                         ("stopped", 4))
        entry, = self.checks()
        self.assertEqual((entry["outcome"], entry["open_write_scopes"]),
                         ("incomplete", ["server process still holds its log"]))

    def test_an_abrupt_end_is_recorded_as_incomplete_coverage_without_the_key(self) -> None:
        h = self.h
        h.behaviors[(h.ids[1], 0)] = "keyboard_interrupt"
        with self.assertRaises(KeyboardInterrupt):
            self.direct_run()
        run_dir = self.runs / self.run_id()
        # As after kill -9 or power loss: no handler ran, so no check was recorded.
        (run_dir / runtime.KEY_CHECK_FILE).unlink()
        metadata = data.read_json(run_dir / "run.json")
        metadata["attempts"][-1]["ended"] = None
        data.write_json(run_dir / "run.json", metadata)
        runner.resume(self.run_id())
        recovery, resumed = self.checks()
        self.assertEqual((recovery["context"], recovery["attempt"], recovery["outcome"],
                          recovery["scope"]), ("recovery", 1, "incomplete", []))
        self.assertEqual((resumed["attempt"], resumed["outcome"], resumed["final"]), (2, "clean", True))
        # Ordinary recovery resumed, and the lost check stays incomplete: a later clean
        # attempt and later recoveries never turn attempt 1 into a clean pass.
        self.assertEqual(data.read_json(run_dir / "run.json")["status"], "completed")
        runtime.record_uncovered_attempts(run_dir, data.read_json(run_dir / "run.json")["attempts"])
        self.assertEqual([(e["attempt"], e["outcome"]) for e in self.checks()],
                         [(1, "incomplete"), (2, "clean")])
        self.assertIsNone(run_store.held(run_dir))  # Not held: crash recovery stays available.
        # Each check used only its own live server key; the lost check was not redone.
        self.assertEqual(self.checked_keys, [server.environment["LLAMA_API_KEY"]
                                             for server in h.servers])
        self.assertEqual(len(self.checked_keys), 2)
        self.assert_no_key_on_disk()


class _DiagnosticCommand(harness.FakeCommand):
    """A plan command child whose merged output is a synthetic byte stream."""

    def __init__(self, h, arguments, output: bytes) -> None:
        super().__init__(h, arguments)
        self.stdout = io.BytesIO(output)


class _CountingStream:
    """A child stream of synthetic bytes produced on demand, never held whole."""

    def __init__(self, total: int, piece: bytes) -> None:
        self.left, self.piece, self.reads, self.position = total, piece, 0, 0

    def read(self, size: int) -> bytes:
        self.reads += 1
        take = min(size, self.left)
        start = self.position % len(self.piece)
        self.left -= take
        self.position += take
        return (self.piece * (take // len(self.piece) + 2))[start:start + take]

    def close(self) -> None:
        pass


class VerificationDiagnosticBoundaryTests(harness.RunnerHarnessCase):
    """Plan verify children: only the parent's fixed summary reaches the retained runner.log."""

    OUTPUT = b"\n".join([
        b"/synthetic/runs/_verification/abc/runtime-verification.json",
        b"runtime build mismatch",
        KEY.encode(),
        b"note " + KEY.encode(),
        b"verification record missing: /synthetic/absolute/path",
        b"\xff\xfe not text",
        b"x" * 400]) + b"\n"

    def run_verify(self, codes: dict[str, tuple[int, int]], hooks=None) -> tuple[bytes, dict]:
        h = self.h
        tracking = h.command_popen

        def popen(command, **kwargs):
            self.assertEqual((kwargs["stdout"], kwargs["stderr"]), (subprocess.PIPE, subprocess.STDOUT))
            tracking(command, **kwargs)
            process = _DiagnosticCommand(h, command[3:], self.OUTPUT)
            h.last_command = process
            return process

        h.command_codes = codes
        h.command_hooks = hooks or {}
        h.command_popen = popen
        self.start(h.steps("verify"))
        return h.state().runner_log.read_bytes(), h.status()

    def assert_no_child_text(self, log: bytes) -> None:
        for line in self.OUTPUT.splitlines():
            self.assertNotIn(line, log)
        for fragment in (KEY.encode(), b"/synthetic/", b"runtime build mismatch", b"note",
                         b"xxxx", b"\xff", str(self.root).encode()):
            self.assertNotIn(fragment, log)

    def summary(self, command: str, exit_line: str) -> bytes:
        location = f"_verification/{self.h.protocol_sha}/{plan_runner_record(command)}"
        return (f"[{command}] record {location} absent\n"
                f"[{command}] child output dropped: {len(self.OUTPUT)} bytes in 7 lines\n"
                f"[{command}] {exit_line}\n").encode()

    def test_only_fixed_parent_summaries_and_the_outcome_are_kept(self) -> None:
        log, status = self.run_verify({})
        self.assertEqual(status["state"], "completed")
        self.assert_no_child_text(log)
        self.assertIn(self.summary("verify-runtime", "exit 0"), log)
        self.assertIn(self.summary("verify-artifact", "exit 0"), log)

    def test_a_failing_child_keeps_its_exit_code(self) -> None:
        log, status = self.run_verify({"verify-runtime": (2, 1)})
        self.assertEqual((status["state"], status["last_event"]["detail"]["exit_code"]),
                         ("stopped", 2))
        self.assertIn(self.summary("verify-runtime", "exit 2"), log)
        self.assertNotIn(b"[verify-artifact]", log)
        self.assert_no_child_text(log)

    def test_a_pause_during_a_verify_child_still_stops_it_and_keeps_only_the_summary(self) -> None:
        h = self.h
        log, status = self.run_verify({"verify-runtime": (0, 10_000)},
                                      {3: lambda: h.control("now")})
        self.assertEqual((status["state"], status["completed_steps"]), ("paused", 0))
        self.assertEqual(h.killed[0][1], 2)  # SIGINT first lets the command clean up.
        self.assertIn(b"[verify-runtime] child output dropped: ", log)
        self.assertIn(self.summary("verify-runtime", "exit -2"), log)  # The SIGINT outcome.
        self.assert_no_child_text(log)
        self.assertFalse(h.sleep_lock.held)

    def test_the_present_record_is_named_from_the_plan_step_not_the_child(self) -> None:
        directory = self.root / "runs" / "_verification" / self.h.protocol_sha
        directory.mkdir(parents=True)
        (directory / "runtime-verification.json").write_bytes(b"synthetic " + KEY.encode())
        log, _status = self.run_verify({})
        self.assertIn(f"[verify-runtime] record _verification/{self.h.protocol_sha}/"
                      "runtime-verification.json present\n".encode(), log)
        self.assert_no_child_text(log)

    def test_capture_is_bounded_and_keeps_only_counts(self) -> None:
        total = 64 * 1024 * 1024 + 5  # Far beyond any buffer; the stream is never held whole.
        stream = _CountingStream(total, b"line " + KEY.encode() + b"\n")
        drain = plan_runner._Drain(stream)
        counts = drain.collect()
        self.assertEqual(counts["bytes"], total)
        self.assertTrue(counts["finished"])
        self.assertEqual(stream.left, 0)
        self.assertGreaterEqual(stream.reads, total // plan_runner.DIAGNOSTIC_CHUNK)
        retained = {name: value for name, value in vars(drain).items()
                    if name not in ("stream", "thread")}
        self.assertTrue(all(isinstance(value, (int, bool)) for value in retained.values()),
                        retained)  # Counters only: no chunk, line or byte buffer.
        line = len(b"line " + KEY.encode() + b"\n")
        self.assertEqual(counts["lines"], total // line + (1 if total % line else 0))
        self.assertEqual(plan_runner._Drain(io.BytesIO(b"a\nb")).collect(),
                         {"bytes": 3, "lines": 2, "finished": True})
        self.assertEqual(plan_runner._Drain(None).collect(),
                         {"bytes": 0, "lines": 0, "finished": True})
        record = Path("/synthetic/_verification/abc/artifact-verification.json")
        self.assertEqual(plan_runner.diagnostic_summary(
            {"bytes": 9, "lines": 2, "finished": False}, record, -9),
            ["record _verification/abc/artifact-verification.json absent",
             "child output dropped: 9 bytes in 2 lines (capture still open at collection)",
             "exit -9"])


def plan_runner_record(command: str) -> str:
    return {"verify-runtime": "runtime-verification.json",
            "verify-artifact": "artifact-verification.json"}[command]


if __name__ == "__main__":
    unittest.main()
