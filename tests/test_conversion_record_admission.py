"""R-01: converted Phi and Gemma targets are admitted only with their conversion record.

Synthetic artifacts and records only; every runtime child is a stub that fails
the test if admission reaches it when it should not.
"""

from __future__ import annotations

from contextlib import ExitStack, redirect_stdout
import hashlib
import io
import json
import os
from pathlib import Path
import tempfile
from typing import Any
import unittest
from unittest.mock import patch

from slm_math_evaluation import model_adapters, runner, runtime
from slm_math_evaluation.data import DataError


ROOT = Path(__file__).parents[1]
NAME = "phi-4-reasoning"
TEMPLATE = model_adapters.PHI_TEMPLATE_SHA256


class ChildStarted(Exception):
    """Raised by the stand-in for the first runtime child; nothing real is started."""


def _sha(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def _target_protocol(artifact_sha: str, record_sha: str | None) -> dict:
    document = json.loads((ROOT / "configs/protocols/protocol.yaml").read_text())
    document["role"] = "target"
    document["model"]["adapter"] = {"id": "phi4-reasoning", "version": "1.0.0"}
    document["model"]["chat_template"] = {"source": "embedded", "sha256": TEMPLATE}
    document["model"]["artifact"].update(file=f"{NAME}-Q4_K_M.gguf", sha256=artifact_sha,
                                         conversion_record_sha256=record_sha)
    document["runtime"]["model_alias"] = NAME
    document["reasoning_mode"] = {"value": "always_on", "provenance": "vendor-template"}
    document["sampling"]["context_length"] = {"value": 16384, "provenance": "local-choice"}
    document["sampling"]["stop"] = {"value": [], "provenance": "local-choice"}
    document["resources"] = {
        "max_memory_gb": {"value": 1, "provenance": "local-choice"},
        "min_free_memory_gb": {"value": 1, "provenance": "local-choice"},
        "stuck_after_awake_s": {"value": 60, "provenance": "local-choice"},
    }
    return document


def _record(artifact_sha: str, **changes) -> dict:
    record = {"record_version": "1", "spec_sha256": "1" * 64,
              "source": {"repo": "synthetic/source", "commit": "2" * 40, "files": []},
              "tool": {"release": "b10412", "script_sha256": "3" * 64, "python_lock_sha256": "4" * 64},
              "intermediate": {"type": "bf16", "sha256": "5" * 64},
              "output": {"file": f"{NAME}-Q4_K_M.gguf", "sha256": artifact_sha,
                         "quantization": "Q4_K_M", "calibration": "none"},
              "chat_template_sha256": TEMPLATE, "started_utc": "synthetic", "ended_utc": "synthetic",
              "host": {"os": "synthetic", "arch": "synthetic", "memory_gb": 1}}
    for key, value in changes.items():
        if key == "output":
            record["output"].update(value)
        else:
            record[key] = value
    return record


class ConversionRecordCase(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        self.models = self.root / "cache" / "models"
        self.models.mkdir(parents=True)
        self.model = self.models / f"{NAME}-Q4_K_M.gguf"
        self.model.write_bytes(b"synthetic converted artifact")
        self.artifact_sha = _sha(self.model.read_bytes())
        self.record_path = self.models / f"{NAME}-conversion-record.json"
        self.write_record(_record(self.artifact_sha))
        self.hashed: list[Path] = []
        real_sha = runtime.sha256_file

        def counting_sha(path: Path) -> str:
            self.hashed.append(Path(path))
            return real_sha(path)

        stack = ExitStack()
        self.addCleanup(stack.close)
        self.children: list[str] = []

        def child(*_args, **_kwargs):
            self.children.append("child")
            raise ChildStarted()

        for target, name, value in (
                (runtime, "sha256_file", counting_sha),
                (runtime, "pinned_paths", lambda _p: (self.models / "llama-b10412" / "llama-server",
                                                      self.model)),
                (runtime, "verify_chat_template", lambda _p, _m: self.template),
                (runtime.subprocess, "run", child),
                (runtime.subprocess, "Popen", child),
                (runner.subprocess, "run", child),
                (runner.subprocess, "Popen", child)):
            stack.enter_context(patch.object(target, name, value))
        stack.enter_context(patch.dict(os.environ, {"SLM_EVAL_RUNS": str(self.root / "runs"),
                                                    "SLM_EVAL_CACHE": str(self.root / "cache")}))
        self.template = TEMPLATE

    def write_record(self, record: dict | bytes) -> str:
        content = record if isinstance(record, bytes) else json.dumps(record).encode()
        self.record_path.write_bytes(content)
        self.record_sha = _sha(content)
        return self.record_sha

    def protocol(self, record_sha: str | None = "pinned", **changes) -> dict:
        document = _target_protocol(self.artifact_sha,
                                    self.record_sha if record_sha == "pinned" else record_sha)
        document.update(changes)
        return document

    def protocol_file(self, document: dict) -> Path:
        path = self.root / "protocol.yaml"
        path.write_text(json.dumps(document))
        return path

    def refusals(self) -> list[tuple[str, int, Any, str]]:
        """Each case mutates the chain, and the code admission must exit with."""
        def missing_record():
            self.record_path.unlink()

        def changed_bytes():
            self.record_path.write_bytes(self.record_path.read_bytes() + b" ")

        def other_output():
            self.write_record(_record("9" * 64))

        def other_file():
            self.write_record(_record(self.artifact_sha, output={"file": "other-Q4_K_M.gguf"}))

        def other_template():
            self.write_record(_record(self.artifact_sha, chat_template_sha256="8" * 64))

        def malformed():
            self.write_record(b"{not json")

        def duplicate_key():
            text = json.dumps(_record(self.artifact_sha))
            self.write_record(text.replace('"record_version": "1"',
                                           '"record_version": "1", "record_version": "1"').encode())

        def unreadable():
            self.record_path.unlink()
            self.record_path.mkdir()

        def symlinked():
            target = self.root / "elsewhere.json"
            target.write_bytes(self.record_path.read_bytes())
            self.record_path.unlink()
            self.record_path.symlink_to(target)

        return [("missing record", 3, missing_record, "missing"),
                ("changed record bytes", 2, changed_bytes, "SHA-256 mismatch"),
                ("record names another artifact", 2, other_output, "different output"),
                ("record names another file", 2, other_file, "different output"),
                ("record names another template", 2, other_template, "chat template"),
                ("malformed record", 2, malformed, "malformed"),
                ("ambiguous duplicate key", 2, duplicate_key, "malformed"),
                ("record is not a file", 3, unreadable, "missing"),
                ("record is a link", 3, symlinked, "missing")]


class SharedCheckTests(ConversionRecordCase):
    def test_valid_chain_returns_the_record_hash(self) -> None:
        self.assertEqual(runtime.verify_conversion_record(
            self.protocol(), self.model, self.artifact_sha, TEMPLATE), self.record_sha)

    def test_pin_must_be_present_and_well_formed(self) -> None:
        for pin in (None, "", "A" * 64, "a" * 63, 7):
            with self.subTest(pin=pin), self.assertRaises(runtime.RuntimeErrorWithCode) as caught:
                runtime.verify_conversion_record(self.protocol(pin), self.model,
                                                 self.artifact_sha, TEMPLATE)
            self.assertEqual(caught.exception.code, 3)
        absent = self.protocol()
        del absent["model"]["artifact"]["conversion_record_sha256"]
        with self.assertRaises(runtime.RuntimeErrorWithCode) as caught:
            runtime.verify_conversion_record(absent, self.model, self.artifact_sha, TEMPLATE)
        self.assertEqual(caught.exception.code, 3)

    def test_artifact_names_outside_the_converter_rule_are_ambiguous(self) -> None:
        for name in ("phi-4-reasoning.gguf", "phi-4-reasoning-Q8_0.gguf", "-Q4_K_M.gguf"):
            with self.subTest(name=name), self.assertRaises(runtime.RuntimeErrorWithCode) as caught:
                runtime.verify_conversion_record(self.protocol(), self.models / name,
                                                 self.artifact_sha, TEMPLATE)
            self.assertEqual(caught.exception.code, 3)

    def test_the_bound_values_are_the_actual_ones(self) -> None:
        with self.assertRaises(runtime.RuntimeErrorWithCode) as caught:
            runtime.verify_conversion_record(self.protocol(), self.model, "7" * 64, TEMPLATE)
        self.assertEqual(caught.exception.code, 2)
        with self.assertRaises(runtime.RuntimeErrorWithCode) as caught:
            runtime.verify_conversion_record(self.protocol(), self.model, self.artifact_sha, None)
        self.assertEqual(caught.exception.code, 2)

    def test_gemma_targets_are_bound_too(self) -> None:
        document = self.protocol()
        document["model"]["adapter"]["id"] = "gemma4"
        self.assertTrue(runtime.conversion_record_required(document))

    def test_legacy_qwen_and_fixture_protocols_keep_their_behaviour(self) -> None:
        legacy = json.loads((ROOT / "configs/protocols/protocol.yaml").read_text())
        fixture = json.loads((ROOT / "configs/protocols/fixture-smollm2-135m.yaml").read_text())
        qwen_target = self.protocol(None)
        qwen_target["model"]["adapter"]["id"] = "qwen3"
        phi_fixture = self.protocol(None, role="fixture")
        for name, document in (("v0.7", legacy), ("qwen fixture", fixture),
                               ("qwen target", qwen_target), ("phi fixture", phi_fixture)):
            with self.subTest(name):
                self.assertFalse(runtime.conversion_record_required(document))
                # No record exists for any of them; nothing is read or refused.
                self.assertIsNone(runtime.verify_conversion_record(
                    document, self.models / "absent.gguf", "0" * 64, None))


class VerifyArtifactAdmissionTests(ConversionRecordCase):
    def test_valid_chain_reaches_the_runtime_child_with_one_artifact_hash(self) -> None:
        with self.assertRaises(ChildStarted):
            runtime.verify_artifact(self.protocol_file(self.protocol()))
        self.assertEqual(self.hashed.count(self.model), 1)
        self.assertEqual(self.children, ["child"])

    def test_refusals_happen_before_any_runtime_child(self) -> None:
        for label, code, mutate, reason in self.refusals():
            with self.subTest(label):
                self.setUp()
                mutate()  # The pin is taken after: it names the current record bytes.
                document = self.protocol()
                with self.assertRaises(runtime.RuntimeErrorWithCode) as caught:
                    runtime.verify_artifact(self.protocol_file(document))
                self.assertEqual(caught.exception.code, code, str(caught.exception))
                self.assertIn(reason, str(caught.exception))
                self.assertEqual(self.children, [])
                self.assertFalse((self.root / "runs").exists())

    def test_null_or_malformed_pin_and_wrong_template_are_refused(self) -> None:
        for pin, code in ((None, 3), ("A" * 64, 3)):
            with self.subTest(pin=pin), self.assertRaises(runtime.RuntimeErrorWithCode) as caught:
                runtime.verify_artifact(self.protocol_file(self.protocol(pin)))
            self.assertEqual(caught.exception.code, code)
        self.template = "8" * 64  # The embedded template differs from the record's.
        with self.assertRaises(runtime.RuntimeErrorWithCode) as caught:
            runtime.verify_artifact(self.protocol_file(self.protocol()))
        self.assertEqual(caught.exception.code, 2)
        self.assertEqual(self.children, [])



class VerifyRuntimeAdmissionTests(ConversionRecordCase):
    """M-02: verify-runtime binds the record before its first runtime child."""

    def test_valid_chain_reaches_the_runtime_child_with_one_artifact_hash(self) -> None:
        with self.assertRaises(ChildStarted):
            runtime.verify_runtime(self.protocol_file(self.protocol()))
        self.assertEqual(self.hashed.count(self.model), 1)
        self.assertEqual(self.children, ["child"])

    def test_refusals_happen_before_any_runtime_child(self) -> None:
        for label, code, mutate, reason in self.refusals():
            with self.subTest(label):
                self.setUp()
                mutate()
                with self.assertRaises(runtime.RuntimeErrorWithCode) as caught:
                    runtime.verify_runtime(self.protocol_file(self.protocol()))
                self.assertEqual(caught.exception.code, code, str(caught.exception))
                self.assertIn(reason, str(caught.exception))
                self.assertEqual(self.children, [])
                self.assertFalse((self.root / "runs").exists())  # No record, no receipt.
        for pin in (None, "A" * 64):
            with self.subTest(pin=pin):
                self.setUp()
                with self.assertRaises(runtime.RuntimeErrorWithCode) as caught:
                    runtime.verify_runtime(self.protocol_file(self.protocol(pin)))
                self.assertEqual(caught.exception.code, 3)
                self.assertEqual(self.children, [])

    def test_qwen_and_fixture_protocols_are_not_bound(self) -> None:
        document = self.protocol(None)
        document["model"]["adapter"]["id"] = "qwen3"
        document["model"]["chat_template"]["sha256"] = model_adapters.QWEN_TEMPLATE_SHA256
        document["runtime"]["model_alias"] = "qwen3-8b"
        document["reasoning_mode"] = {"value": "hybrid", "provenance": "inferred"}
        self.record_path.unlink()
        with self.assertRaises(ChildStarted):
            runtime.verify_runtime(self.protocol_file(document))

class RunAdmissionTests(ConversionRecordCase):
    def setUp(self) -> None:
        super().setUp()
        stack = ExitStack()
        self.addCleanup(stack.close)
        problem = "Synthetic problem: 1 + 1?"
        self.problem = problem
        for target, name, value in (
                (runner, "_verification_copies", lambda _sha, _p: {}),
                (runner, "_verified_record", lambda *_a: b"{}"),
                (runner, "_source_rows", lambda _m, ids: {i: {"problem": problem, "answer": "2"}
                                                          for i in ids}),
                (runner, "_host", lambda: {"os": "synthetic", "arch": "synthetic", "memory_gb": 8})):
            stack.enter_context(patch.object(target, name, value))
        stack.enter_context(redirect_stdout(io.StringIO()))

    def manifest_file(self, document: dict) -> Path:
        manifest = {"source": document["dataset"]["source"],
                    "items": [{"id": "train/synthetic", "role": "dev",
                               "content_sha256": _sha(self.problem.encode())}],
                    "tiers": {"smoke": ["train/synthetic"]}, "exclusions": []}
        path = self.root / "manifest.json"
        path.write_text(json.dumps(manifest))
        return path

    def start(self, document: dict) -> None:
        runner.start(self.protocol_file(document), self.manifest_file(document), "smoke", 1, 0)

    def test_valid_chain_reaches_the_first_runtime_child(self) -> None:
        with self.assertRaises(ChildStarted):
            self.start(self.protocol())
        self.assertEqual(self.hashed.count(self.model), 1)

    def test_start_refuses_before_any_runtime_child(self) -> None:
        for label, code, mutate, reason in self.refusals():
            with self.subTest(label):
                self.setUp()
                mutate()  # The pin is taken after: it names the current record bytes.
                with self.assertRaises(DataError) as caught:
                    self.start(self.protocol())
                self.assertEqual(caught.exception.code, code, str(caught.exception))
                self.assertIn(reason, str(caught.exception))
                self.assertEqual(self.children, [])
        for pin in (None, "A" * 64):
            with self.subTest(pin=pin):
                self.setUp()
                with self.assertRaises(DataError) as caught:
                    self.start(self.protocol(pin))
                self.assertEqual(caught.exception.code, 3)
                self.assertEqual(self.children, [])

    def test_a_resume_that_would_launch_rechecks_the_record(self) -> None:
        with self.assertRaises(ChildStarted):
            self.start(self.protocol())
        run_id = next(p.name for p in (self.root / "runs").iterdir() if not p.name.startswith("_"))
        self.children.clear()
        original = self.record_path.read_bytes()
        self.record_path.write_bytes(original + b"\n")  # Changed bytes.
        with self.assertRaises(DataError) as caught:
            runner.resume(run_id)
        self.assertEqual(caught.exception.code, 2)
        self.record_path.unlink()  # Missing record.
        with self.assertRaises(DataError) as caught:
            runner.resume(run_id)
        self.assertEqual(caught.exception.code, 3)
        self.record_path.write_bytes(original)
        self.template = "8" * 64  # The embedded template no longer matches the record.
        with self.assertRaises(DataError) as caught:
            runner.resume(run_id)
        self.assertEqual(caught.exception.code, 2)
        self.assertEqual(self.children, [])
        self.template = TEMPLATE  # The intact chain still reaches the child on resume.
        with self.assertRaises(ChildStarted):
            runner.resume(run_id)

    def test_legacy_protocol_run_is_unchanged(self) -> None:
        legacy = json.loads((ROOT / "configs/protocols/protocol.yaml").read_text())
        legacy["model"]["artifact"]["sha256"] = self.artifact_sha
        with patch.object(runtime, "pinned_paths", lambda _p: (self.root / "server", self.model)):
            with self.assertRaises(ChildStarted):
                self.start(legacy)


if __name__ == "__main__":
    unittest.main()
