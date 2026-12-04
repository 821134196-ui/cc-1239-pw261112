"""探针编译器三态判定测试。"""
import unittest

from probe_drill.compiler import compile_fleet, compile_plan, overall_fidelity
from probe_drill.model import (
    CompilePolicy,
    Fidelity,
    Generation,
    NodeProfile,
    ProbeKind,
    ReadinessContract,
)

CLASSIC = ReadinessContract(name="classic", port=8080)
BUSINESS = ReadinessContract(
    name="business", port=8080, request_classes=("business.order",),
    critical_request="business.order",
)


class TestCompiler(unittest.TestCase):
    def test_legacy_classic_contract_is_equivalent(self):
        plan = compile_plan(CLASSIC, NodeProfile.legacy("old-1"))
        self.assertIs(plan.fidelity, Fidelity.EQUIVALENT)
        self.assertTrue(plan.deployable)
        self.assertEqual(plan.steps[0].kind, ProbeKind.PROCESS_PORT)
        self.assertEqual(plan.assurance, "process_port")

    def test_modern_classic_contract_also_equivalent_with_composite(self):
        plan = compile_plan(CLASSIC, NodeProfile.modern("new-1"))
        self.assertIs(plan.fidelity, Fidelity.EQUIVALENT)
        self.assertEqual([s.key for s in plan.steps], ["process_port"])

    def test_legacy_business_contract_degrades_to_process_port(self):
        plan = compile_plan(BUSINESS, NodeProfile.legacy("old-1"))
        self.assertIs(plan.fidelity, Fidelity.DEGRADED)
        self.assertTrue(plan.deployable)
        self.assertEqual(plan.covered_requests, ())
        self.assertEqual(plan.uncovered_requests, ("business.order",))
        self.assertEqual([s.kind for s in plan.steps], [ProbeKind.PROCESS_PORT])
        self.assertIn("business.order", plan.rationale)
        # 降级计划必须显式携带缺口，而不是伪装成等价。
        self.assertTrue(plan.uncovered_requests)

    def test_modern_business_contract_is_equivalent_with_request_step(self):
        plan = compile_plan(BUSINESS, NodeProfile.modern("new-1"))
        self.assertIs(plan.fidelity, Fidelity.EQUIVALENT)
        keys = plan.step_keys
        self.assertIn("process_port", keys)
        self.assertIn("request:business.order", keys)
        self.assertEqual(plan.covered_requests, ("business.order",))
        self.assertEqual(plan.uncovered_requests, ())
        req = plan.request_step("business.order")
        self.assertIsNotNone(req)
        self.assertTrue(req.faithful)

    def test_modern_with_partial_request_support_degrades(self):
        # 新节点支持请求探针，但只支持 ping，不支持契约要求的 business.order
        profile = NodeProfile.modern("new-ping-only", supported_requests=("ping",))
        plan = compile_plan(BUSINESS, profile)
        self.assertIs(plan.fidelity, Fidelity.DEGRADED)
        self.assertEqual(plan.uncovered_requests, ("business.order",))
        self.assertIsNone(plan.request_step("business.order"))

    def test_deny_degraded_policy_blocks_legacy_binding(self):
        policy = CompilePolicy(deny_degraded_for_release=True)
        plan = compile_plan(BUSINESS, NodeProfile.legacy("old-1"), policy)
        self.assertIs(plan.fidelity, Fidelity.BLOCKED)
        self.assertFalse(plan.deployable)
        self.assertEqual(plan.uncovered_requests, ("business.order",))

    def test_disallow_fallback_also_blocks(self):
        policy = CompilePolicy(allow_degraded_fallback=False)
        plan = compile_plan(BUSINESS, NodeProfile.legacy("old-1"), policy)
        self.assertIs(plan.fidelity, Fidelity.BLOCKED)
        self.assertFalse(plan.deployable)

    def test_node_without_any_capability_blocks(self):
        profile = NodeProfile(
            node_id="bare", generation=Generation.LEGACY,
            supported_kinds=frozenset(),
        )
        plan = compile_plan(BUSINESS, profile)
        self.assertIs(plan.fidelity, Fidelity.BLOCKED)
        self.assertFalse(plan.deployable)

    def test_fleet_overall_verdict_and_serialization(self):
        profiles = [NodeProfile.legacy("old-1"), NodeProfile.modern("new-1")]
        plans = compile_fleet(BUSINESS, profiles)
        self.assertIs(overall_fidelity(plans), Fidelity.DEGRADED)
        d = plans["old-1"].to_dict()
        self.assertEqual(d["fidelity"], "explicit_degradation")
        self.assertIn("steps", d)
        # JSON 可序列化
        import json
        json.dumps(plans, default=lambda o: o.to_dict() if hasattr(o, "to_dict") else str(o))

    def test_strict_fleet_overall_is_blocked(self):
        profiles = [NodeProfile.legacy("old-1"), NodeProfile.modern("new-1")]
        plans = compile_fleet(BUSINESS, profiles, CompilePolicy(deny_degraded_for_release=True))
        self.assertIs(overall_fidelity(plans), Fidelity.BLOCKED)


if __name__ == "__main__":
    unittest.main()
