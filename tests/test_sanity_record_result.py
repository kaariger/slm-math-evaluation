"""Sanity result fields written by the CLI with stand-in converter tools."""

from __future__ import annotations

import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from slm_math_evaluation import cli, converter, data
from test_converter import Response, _fixture_spec, _sha


class SanityRecordResultTests(unittest.TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.spec_path = _fixture_spec(root)
        spec = json.loads(self.spec_path.read_text())
        reference_bytes = b"reference gguf"
        spec["sanity"]["reference"] = {
            "repo": "publisher/reference", "commit": "b" * 40,
            "file": "reference.gguf", "sha256": _sha(reference_bytes),
        }
        self.spec_path.write_text(json.dumps(spec))

        models = root / "cache" / "models"
        models.mkdir(parents=True)
        output = models / "fixture-1-Q4_K_M.gguf"
        output.write_bytes(b"converted gguf")
        data.write_json(models / "fixture-1-conversion-record.json", {
            "spec_sha256": data.sha256_file(self.spec_path),
            "output": {"sha256": data.sha256_file(output)},
        })
        self.sanity_path = models / "fixture-1-sanity-record.json"

        self.enterContext(patch.dict(os.environ, {
            "SLM_EVAL_CACHE": str(root / "cache"),
            "SLM_EVAL_SCRATCH": str(root / "scratch"),
            "SLM_EVAL_FLOOR_GB": "0",
            "SLM_EVAL_SCRATCH_FLOOR_GB": "0",
            "SLM_EVAL_SANITY_TEXT": str(root / "sanity.txt"),
        }))
        self.enterContext(patch.object(
            converter, "_tools", return_value=(Path("python"), Path("quantize"), Path("ppl")),
        ))
        self.enterContext(patch.object(converter, "_open", return_value=Response(reference_bytes)))

    def run_sanity(self, converted_perplexity: float) -> int:
        with patch.object(converter, "_perplexity", side_effect=[converted_perplexity, 1.0]):
            return cli.main(["model", "sanity", "--spec", str(self.spec_path)])

    def test_passing_sanity_writes_true(self) -> None:
        self.assertEqual(self.run_sanity(1.0), 0)
        record = json.loads(self.sanity_path.read_bytes())
        self.assertIs(record["passed"], True)
        self.assertEqual(record["status"], "passed")

    def test_reference_ratio_failure_writes_false_and_exits_one(self) -> None:
        self.assertEqual(self.run_sanity(2.0), 1)
        record = json.loads(self.sanity_path.read_bytes())
        self.assertGreater(record["ratio"], record["max_perplexity_ratio"])
        self.assertIs(record["passed"], False)
        self.assertEqual(record["status"], "failed")
