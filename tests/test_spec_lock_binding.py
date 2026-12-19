"""Committed model specs bind the committed conversion lock (§12.1)."""

from __future__ import annotations

import hashlib
from pathlib import Path
import unittest

import yaml

from slm_math_evaluation import converter


ROOT = Path(__file__).resolve().parents[1]
SPECS = ROOT / "configs/models"
LOCK = ROOT / "tooling/conversion/poetry.lock"
BOUND = {"phi-4-reasoning", "phi-4-reasoning-plus", "gemma-4-12b",
         "fixture-smollm2-135m-instruct"}


def _locked_specs() -> dict[str, Path]:
    specs = {}
    for path in sorted(SPECS.glob("*.yaml")):
        spec = yaml.safe_load(path.read_bytes())
        tool = (spec.get("conversion") or {}).get("tool") or {}
        if "python_lock_sha256" in tool:
            specs[path.stem] = path
    return specs


class SpecLockBindingTest(unittest.TestCase):
    def test_converter_reads_the_committed_lock(self) -> None:
        self.assertEqual(converter.LOCK, LOCK)

    def test_every_lock_bearing_spec_is_present(self) -> None:
        self.assertTrue(BOUND <= set(_locked_specs()))

    def test_each_spec_binds_the_committed_lock(self) -> None:
        lock_sha = hashlib.sha256(LOCK.read_bytes()).hexdigest()
        for name, path in _locked_specs().items():
            with self.subTest(spec=name):
                spec = yaml.safe_load(path.read_bytes())
                self.assertEqual(spec["conversion"]["tool"]["python_lock_sha256"], lock_sha)
                converter.read_spec(path)  # The converter's own §12.1 and lock checks.


if __name__ == "__main__":
    unittest.main()
