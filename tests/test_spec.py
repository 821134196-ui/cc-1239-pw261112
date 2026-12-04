"""JSON 规格加载与 CLI compile 子命令测试。"""
import io
import contextlib
import unittest
from pathlib import Path

from probe_drill.cli import main
from probe_drill.compiler import compile_fleet, overall_fidelity
from probe_drill.model import Fidelity
from probe_drill.spec import load_spec

SPEC_DIR = Path(__file__).resolve().parent.parent / "specs"


class TestSpecLoader(unittest.TestCase):
    def test_business_spec_compiles_mixed_fleet(self):
        contract, profiles, policy = load_spec(SPEC_DIR / "readiness-business.json")
        self.assertEqual(contract.request_classes, ("business.order",))
        self.assertEqual(len(profiles), 6)
        plans = compile_fleet(contract, profiles, policy)
        verdicts = {p.fidelity for p in plans.values()}
        self.assertIn(Fidelity.EQUIVALENT, verdicts)
        self.assertIn(Fidelity.DEGRADED, verdicts)
        self.assertIs(overall_fidelity(plans), Fidelity.DEGRADED)
        # 旧节点缺口被显式登记
        self.assertEqual(plans["legacy-a"].uncovered_requests, ("business.order",))

    def test_strict_spec_overall_blocked(self):
        contract, profiles, policy = load_spec(SPEC_DIR / "readiness-strict.json")
        self.assertTrue(policy.deny_degraded_for_release)
        plans = compile_fleet(contract, profiles, policy)
        self.assertIs(plans["legacy-a"].fidelity, Fidelity.BLOCKED)
        self.assertFalse(plans["legacy-a"].deployable)
        self.assertIs(overall_fidelity(plans), Fidelity.BLOCKED)

    def test_cli_compile_text_and_exit_codes(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc_ok = main(["compile", "--spec", str(SPEC_DIR / "readiness-business.json")])
        self.assertEqual(rc_ok, 0)
        self.assertIn("逻辑等价", buf.getvalue())
        self.assertIn("明确降级", buf.getvalue())

        buf2 = io.StringIO()
        with contextlib.redirect_stdout(buf2):
            rc_block = main(["compile", "--spec", str(SPEC_DIR / "readiness-strict.json")])
        self.assertEqual(rc_block, 3)
        self.assertIn("不能发布", buf2.getvalue())

        buf3 = io.StringIO()
        with contextlib.redirect_stdout(buf3):
            rc_json = main(["compile", "--spec", str(SPEC_DIR / "readiness-business.json"), "--json"])
        self.assertEqual(rc_json, 0)
        self.assertIn('"overall_fidelity": "explicit_degradation"', buf3.getvalue())


if __name__ == "__main__":
    unittest.main()
