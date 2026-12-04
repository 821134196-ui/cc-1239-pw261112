"""观测总线与发布器核算测试：迟到、epoch 栅栏、三值健康、降级计数。"""
import unittest

from probe_drill.bus import ObservationBus
from probe_drill.compiler import compile_plan
from probe_drill.model import (
    CompilePolicy,
    HealthVerdict,
    NodeProfile,
    Observation,
    ReadinessContract,
)
from probe_drill.publisher import HealthPublisher, PublisherPolicy

BUSINESS = ReadinessContract(
    name="business", port=8080, request_classes=("business.order",),
    freshness_ticks=4,
)


def make_publisher(profile, policy=None, contract=BUSINESS):
    plan = compile_plan(contract, profile, CompilePolicy())
    pub = HealthPublisher(policy or PublisherPolicy())
    pub.install_plans({profile.node_id: plan}, tick=0)
    return pub, plan


def obs(node, key, tick, ok, epoch=0, arrive=None):
    return Observation(
        obs_id=f"o-{node}-{key}-{tick}-{epoch}",
        node_id=node, step_key=key, exec_tick=tick,
        arrive_tick=tick if arrive is None else arrive,
        epoch=epoch, ok=ok,
    )


class TestObservationBus(unittest.TestCase):
    def test_late_observation_not_visible_before_arrival(self):
        bus = ObservationBus(delays={("n1", "request:business.order"): 3})
        bus.emit("n1", "request:business.order", exec_tick=4, epoch=1, ok=False)
        self.assertEqual(bus.drain(6), [])          # arrive = 7
        self.assertEqual(len(bus.drain(7)), 1)
        self.assertEqual(bus.pending_count(), 0)

    def test_fixed_delay_map_applies_per_key(self):
        bus = ObservationBus({
            ("n1", "process_port"): 2,
            ("n1", "request:business.order"): 2,
        })
        bus.emit("n1", "process_port", 0, 0, True)
        bus.emit("n1", "request:business.order", 0, 0, True)
        self.assertEqual(bus.drain(1), [])
        self.assertEqual(len(bus.drain(2)), 2)


class TestPublisherAccounting(unittest.TestCase):
    def test_missing_evidence_is_unknown_not_healthy(self):
        pub, _ = make_publisher(NodeProfile.modern("new-1"))
        h = pub.evaluate("new-1", tick=0)
        self.assertIs(h.verdict, HealthVerdict.UNKNOWN)
        self.assertFalse(h.is_counted_healthy(pub.policy))

    def test_business_pass_confirms_business_certification(self):
        pub, _ = make_publisher(NodeProfile.modern("new-1"))
        pub.ingest([
            obs("new-1", "process_port", 0, True),
            obs("new-1", "request:business.order", 0, True),
        ], tick=0)
        h = pub.evaluate("new-1", tick=0)
        self.assertIs(h.verdict, HealthVerdict.HEALTHY)
        self.assertEqual(h.certification.value, "business_confirmed")
        self.assertIn("new-1", pub.routable_nodes(0))

    def test_business_failure_is_unhealthy_and_not_routable(self):
        pub, _ = make_publisher(NodeProfile.modern("new-1"))
        pub.ingest([
            obs("new-1", "process_port", 5, True),
            obs("new-1", "request:business.order", 5, False),
        ], tick=5)
        h = pub.evaluate("new-1", tick=5)
        self.assertIs(h.verdict, HealthVerdict.UNHEALTHY)
        self.assertTrue(h.business_dead)
        self.assertEqual(pub.routable_nodes(5), [])

    def test_legacy_proxy_pass_is_proxy_only_and_excluded_strictly(self):
        pub, plan = make_publisher(NodeProfile.legacy("old-1"))
        self.assertEqual(plan.fidelity.value, "explicit_degradation")
        pub.ingest([obs("old-1", "process_port", 3, True)], tick=3)
        h = pub.evaluate("old-1", tick=3)
        self.assertIs(h.verdict, HealthVerdict.HEALTHY)
        self.assertEqual(h.certification.value, "proxy_only")
        # 严格业务核算：代理通过不等于业务健康
        self.assertFalse(h.is_counted_healthy(pub.policy))
        self.assertEqual(pub.routable_nodes(3), [])
        # 放宽 strict_business_count 后才计入
        loose = PublisherPolicy(strict_business_count=False)
        pub2, _ = make_publisher(NodeProfile.legacy("old-1"), loose)
        pub2.ingest([obs("old-1", "process_port", 3, True)], tick=3)
        self.assertIn("old-1", pub2.routable_nodes(3))

    def test_stale_observation_becomes_unknown(self):
        pub, _ = make_publisher(NodeProfile.modern("new-1"),
                                PublisherPolicy(freshness_ticks=2))
        pub.ingest([
            obs("new-1", "process_port", 0, True),
            obs("new-1", "request:business.order", 0, True),
        ], tick=0)
        h = pub.evaluate("new-1", tick=5)  # age=5 > 2
        self.assertIs(h.verdict, HealthVerdict.UNKNOWN)

    def test_epoch_fence_rejects_late_old_epoch_success(self):
        pub, _ = make_publisher(NodeProfile.modern("new-1"))
        pub.fence_node("new-1", epoch=1, tick=4, reason="upgrade")
        # 升级前执行的成功探针此刻才迟到（epoch=0）
        late_old = obs("new-1", "request:business.order", tick=3, ok=True,
                       epoch=0, arrive=6)
        pp_old = obs("new-1", "process_port", tick=3, ok=True, epoch=0, arrive=6)
        pub.ingest([late_old, pp_old], tick=6)
        self.assertEqual(pub.dropped_stale_epoch, 2)
        h = pub.evaluate("new-1", tick=6)
        self.assertIs(h.verdict, HealthVerdict.UNKNOWN)
        self.assertEqual(pub.routable_nodes(6), [])
        # 新 epoch 的失败证据到达后立即判死
        pub.ingest([
            obs("new-1", "process_port", 6, True, epoch=1),
            obs("new-1", "request:business.order", 6, False, epoch=1),
        ], tick=6)
        h2 = pub.evaluate("new-1", tick=6)
        self.assertIs(h2.verdict, HealthVerdict.UNHEALTHY)
        self.assertTrue(h2.business_dead)

    def test_out_of_order_ingest_keeps_newest_exec(self):
        pub, _ = make_publisher(NodeProfile.modern("new-1"))
        pub.ingest([
            obs("new-1", "request:business.order", tick=2, ok=False, epoch=0),
            obs("new-1", "request:business.order", tick=1, ok=True, epoch=0),
            obs("new-1", "process_port", tick=2, ok=True),
        ], tick=5)
        h = pub.evaluate("new-1", tick=5)
        # exec=2 的失败比 exec=1 的成功新，应以失败为准
        self.assertIs(h.verdict, HealthVerdict.UNHEALTHY)

    def test_naive_policy_counts_missing_as_healthy_but_keeps_failures(self):
        naive = PublisherPolicy(unknown_as_healthy=True, epoch_fencing=False,
                                strict_business_count=False)
        pub, _ = make_publisher(NodeProfile.modern("new-1"), naive)
        # 没有任何观测 -> 朴素策略仍判健康（这正是危险反模式）
        h = pub.evaluate("new-1", tick=0)
        self.assertIs(h.verdict, HealthVerdict.HEALTHY)
        self.assertIn("new-1", pub.routable_nodes(0))
        # 但确认的失败仍然能被抓到
        pub.ingest([obs("new-1", "request:business.order", 1, False)], tick=1)
        h2 = pub.evaluate("new-1", tick=1)
        self.assertIs(h2.verdict, HealthVerdict.UNHEALTHY)


if __name__ == "__main__":
    unittest.main()
