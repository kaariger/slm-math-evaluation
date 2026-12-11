"""The four K2 target protocols are bound to their approved values and pass the product's checks.

Configuration checks only: no model file, runtime binary, server or network is used.
"""

from __future__ import annotations

from pathlib import Path
import unittest
from unittest.mock import patch

from slm_math_evaluation import model_adapters, runner, runtime


ROOT = Path(__file__).parents[1]
PROTOCOLS = ROOT / "configs/protocols"
MAX_OUTPUT_TOKENS = 14000
# Largest rendered dev-tier prompt measured for each adapter, in tokens.
PROMPT_MAXIMUM = {"phi4-reasoning": 1490, "gemma4": 1345}

EXPECTED = {
    "phi-4-reasoning-v1.yaml": {
        "adapter": "phi4-reasoning", "alias": "phi-4-reasoning",
        "mode": ("always_on", "vendor-template"), "template": model_adapters.PHI_TEMPLATE_SHA256,
        "server_reasoning": "auto", "template_arguments": {},
        "max_memory_gb": 27,
    },
    "phi-4-reasoning-plus-v1.yaml": {
        "adapter": "phi4-reasoning", "alias": "phi-4-reasoning-plus",
        "mode": ("always_on", "vendor-template"), "template": model_adapters.PHI_TEMPLATE_SHA256,
        "server_reasoning": "auto", "template_arguments": {},
        "max_memory_gb": 27,
    },
    "gemma-4-12b-v1.yaml": {
        "adapter": "gemma4", "alias": "gemma-4-12b",
        "mode": ("thinking_on", "local-choice"), "template": model_adapters.GEMMA_TEMPLATE_SHA256,
        "server_reasoning": "auto", "template_arguments": {"enable_thinking": True},
        "max_memory_gb": 14,
    },
    "gemma-4-12b-thinking-off-v1.yaml": {
        "adapter": "gemma4", "alias": "gemma-4-12b",
        "mode": ("thinking_off", "local-choice"), "template": model_adapters.GEMMA_TEMPLATE_SHA256,
        "server_reasoning": "auto", "template_arguments": {"enable_thinking": False},
        "max_memory_gb": 14,
    },
}


class TargetProtocolTests(unittest.TestCase):
    def _load(self, name: str) -> tuple[dict, str]:
        return runtime.read_protocol(PROTOCOLS / name)

    def test_identity_mode_and_template_pin(self):
        for name, expected in EXPECTED.items():
            with self.subTest(protocol=name):
                protocol, _ = self._load(name)
                self.assertEqual(protocol["protocol_version"], name.removesuffix(".yaml"))
                self.assertEqual(protocol["role"], "target")
                self.assertEqual(protocol["model"]["adapter"],
                                 {"id": expected["adapter"], "version": "1.0.0"})
                self.assertEqual(protocol["runtime"]["model_alias"], expected["alias"])
                value, provenance = expected["mode"]
                self.assertEqual(protocol["reasoning_mode"],
                                 {"value": value, "provenance": provenance})
                self.assertEqual(protocol["model"]["chat_template"],
                                 {"source": "embedded", "sha256": expected["template"]})
                adapter = model_adapters.from_protocol(protocol)
                self.assertEqual((adapter.id, adapter.alias), (expected["adapter"], expected["alias"]))
                self.assertTrue(runtime.template_pin_valid(protocol, adapter))
                self.assertTrue(runtime.conversion_record_required(protocol))
                self.assertEqual(runtime.template_arguments(protocol), expected["template_arguments"])

    def test_server_arguments_bind_the_protocol(self):
        for name, expected in EXPECTED.items():
            with self.subTest(protocol=name):
                protocol, _ = self._load(name)
                server, model = Path("/placeholder/llama-server"), Path("/placeholder/model.gguf")
                arguments = runtime.server_arguments(server, model, 54321, protocol)
                value = lambda flag: arguments[arguments.index(flag) + 1]
                self.assertEqual(arguments[:3], [str(server), "--model", str(model)])
                self.assertEqual(value("--alias"), expected["alias"])
                self.assertEqual(value("--host"), "127.0.0.1")
                self.assertEqual(value("--port"), "54321")
                self.assertEqual(int(value("--ctx-size")), protocol["runtime"]["context_size"])
                self.assertEqual(value("--reasoning"), expected["server_reasoning"])
                self.assertEqual(value("--reasoning-format"), "none")
                self.assertIn("--no-webui", arguments)

    def test_runner_protocol_and_resource_checks(self):
        for name, expected in EXPECTED.items():
            with self.subTest(protocol=name):
                protocol, _ = self._load(name)
                runner._protocol_check(protocol)
                resources = {key: entry["value"] for key, entry in protocol["resources"].items()}
                self.assertEqual(resources, {"max_memory_gb": expected["max_memory_gb"],
                                             "min_free_memory_gb": 2, "stuck_after_awake_s": 300})
                # The evaluation host has 32 GiB; the check must pass there whatever this host has.
                runner._resource_host_check(protocol, {"memory_gb": 32.0})
                below = {"memory_gb": expected["max_memory_gb"] - 0.01}
                with self.assertRaises(runner.DataError):
                    runner._resource_host_check(protocol, below)

    def test_context_holds_the_longest_prompt_and_the_output_cap(self):
        for name, expected in EXPECTED.items():
            with self.subTest(protocol=name):
                protocol, _ = self._load(name)
                context = protocol["runtime"]["context_size"]
                self.assertEqual(context, protocol["sampling"]["context_length"]["value"])
                self.assertEqual(protocol["sampling"]["max_output_tokens"]["value"], MAX_OUTPUT_TOKENS)
                self.assertGreaterEqual(context, MAX_OUTPUT_TOKENS + PROMPT_MAXIMUM[expected["adapter"]])

    def test_checks_need_no_runtime_child(self):
        with patch("subprocess.Popen", side_effect=AssertionError("no child may start")), \
                patch("subprocess.run", side_effect=AssertionError("no child may start")):
            for name in EXPECTED:
                with self.subTest(protocol=name):
                    protocol, _ = self._load(name)
                    runner._protocol_check(protocol)
                    runtime.server_arguments(Path("/placeholder/llama-server"),
                                             Path("/placeholder/model.gguf"), 54321, protocol)


if __name__ == "__main__":
    unittest.main()
