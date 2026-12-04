"""端到端演练测试：两代混跑、探针迟到、两种排序对比、三态发布决策。"""
import json
import tempfile
import unittest
from pathlib import Path

from probe_drill.drill import run_comparison, run_drill
from probe_drill.model import CompilePolicy, Strategy
from probe_drill.publisher import PublisherPolicy
from probe_drill.scenarios import make_scenario, mixed_generation_late_scenario
from probe_drill.report import render_comparison_text, write_artifacts


class TestCanonicalDrill(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.scn = mixed_generation_late_scenario()
        cls.probe = run_drill(Strategy.PROBE_FIRST, cls.scn)
        cls.service = run_drill(Strategy.SERVICE_FIRST, cls.scn)
        cls.strict = run_drill(
            Strategy.PROBE_FIRST, cls.scn,
            compile_policy=CompilePolicy(deny_degraded_for_release=True),
        )
        cls.naive = run_drill(
            Strategy.PROBE_FIRST, cls.scn,
            publisher_policy=PublisherPolicy(
                unknown_as_healthy=True, epoch_fencing=False,
                strict_business_count=False,
            ),
        )
        cls.cmp = run_comparison()

    def test_probe_first_never_counts_business_dead_as_healthy(self):
        r = self.probe
        self.assertEqual(r.outcome, "blocked_rolled_back")
        # 核心安全指标必须为 0
        self.assertEqual(r.misclassified_business_dead_node_ticks, 0,
                         msg=r.misclass_samples[:5])
        self.assertEqual(r.requests_failed, 0)
        # 只升级了第一批（混编 B0），闸门在 modern-a 失败信号到达后 BLOCK
        self.assertEqual(r.batches_upgraded, 1)
        self.assertEqual(r.batches_gated, 0)
        self.assertEqual(r.first_upgrade_tick, 4)
        self.assertEqual(r.first_detect_tick, 7)      # 失败信号迟到 3 tick
        self.assertEqual(r.detection_delay_ticks, 3)
        self.assertEqual(r.rollback_start_tick, 8)
        self.assertEqual(r.recovered_tick, 11)
        # 编译三态在报告中都有据可查（等价×3 + 降级×3）
        self.assertEqual(r.compiler_verdicts,
                         {"logically_equivalent": 3, "explicit_degradation": 3})
        gate_verdicts = [d["verdict"] for d in r.gate_decisions]
        self.assertIn("hold", gate_verdicts)
        self.assertEqual(gate_verdicts[-1], "block")

    def test_service_first_counts_dead_replicas_through_whole_rollout(self):
        r = self.service
        self.assertEqual(r.outcome, "blocked_rolled_back")
        self.assertEqual(r.batches_upgraded, 3)
        self.assertEqual(r.batches_gated, 3)
        # 旧进程+端口口径下，25 个副本-tick 的业务死副本被算进健康集合
        self.assertEqual(r.misclassified_business_dead_node_ticks, 25)
        # 这些误算直接转化为 26 个发往坏副本的失败业务请求
        self.assertEqual(r.requests_failed, 26)
        self.assertEqual(r.requests_dropped, 30)
        # 换探针发生在全部迁移之后，故障确认显著更晚
        self.assertEqual(r.swap_tick, 8)
        self.assertEqual(r.first_detect_tick, 10)
        self.assertEqual(r.detection_delay_ticks, 9)
        gate_verdicts = [d["verdict"] for d in r.gate_decisions]
        self.assertEqual(gate_verdicts.count("go"), 3)
        self.assertNotIn("block", gate_verdicts)  # 旧探针窗口内闸门全部放行

    def test_strict_policy_refuses_before_any_change(self):
        r = self.strict
        self.assertEqual(r.outcome, "refused")
        self.assertEqual(r.batches_upgraded, 0)
        self.assertEqual(r.requests_offered, 0)
        self.assertEqual(r.misclassified_business_dead_node_ticks, 0)
        self.assertEqual(r.compiler_verdicts,
                         {"logically_equivalent": 3, "cannot_release": 3})
        self.assertTrue(any(e["category"] == "report"
                            and e["verdict"] == "cannot_release"
                            for e in r.events))

    def test_naive_accounting_defeats_probe_first_benefit(self):
        r = self.naive
        self.assertEqual(r.batches_upgraded, 3)  # 闸门被朴素记账全部放行
        self.assertGreater(r.misclassified_business_dead_node_ticks, 0)
        self.assertEqual(r.misclassified_business_dead_node_ticks, 16)
        self.assertEqual(r.requests_failed, 18)
        # 对照路线的风险显著高于正确核算的先换探针
        self.assertGreater(r.misclassified_business_dead_node_ticks,
                           self.probe.misclassified_business_dead_node_ticks)
        self.assertGreater(r.requests_failed, self.probe.requests_failed)

    def test_ordering_comparison_direction(self):
        p, s = self.probe, self.service
        # 题目要求比较的核心结论：先换探针在安全指标上严格优于先迁服务
        self.assertEqual(p.misclassified_business_dead_node_ticks, 0)
        self.assertGreater(s.misclassified_business_dead_node_ticks, 0)
        self.assertLess(p.requests_failed, s.requests_failed)
        self.assertLess(p.detection_delay_ticks, s.detection_delay_ticks)

    def test_determinism(self):
        r2 = run_drill(Strategy.PROBE_FIRST, mixed_generation_late_scenario())
        keys = ("outcome", "misclassified_business_dead_node_ticks",
                "requests_failed", "first_detect_tick", "series")
        for k in keys:
            self.assertEqual(getattr(self.probe, k), getattr(r2, k), msg=k)

    def test_late_delay_sweep_preserves_safety_invariant(self):
        # 关键失败信号迟到 0..8 tick 扫描：严格核算下误算必须恒为 0、失败请求恒为 0
        for delay in range(0, 9):
            scn = make_scenario(
                late_delays={("modern-a", "request:business.order"): delay},
            )
            r = run_drill(Strategy.PROBE_FIRST, scn)
            self.assertEqual(
                r.misclassified_business_dead_node_ticks, 0,
                msg=f"delay={delay} misclass={r.misclass_samples[:3]}",
            )
            self.assertEqual(r.requests_failed, 0, msg=f"delay={delay} failed>0")
            self.assertIn(r.outcome, ("blocked_rolled_back",))

    def test_report_renders_and_artifacts_write(self):
        text = render_comparison_text(self.cmp)
        for phrase in ("逻辑等价", "明确降级", "不能发布", "先换探针", "先迁服务",
                      "业务死副本被计健康"):
            self.assertIn(phrase, text)
        with tempfile.TemporaryDirectory() as td:
            paths = write_artifacts(self.cmp, td)
            self.assertTrue(Path(paths["json"]).exists())
            self.assertTrue(Path(paths["markdown"]).exists())
            data = json.loads(Path(paths["json"]).read_text(encoding="utf-8"))
            self.assertEqual(set(data["reports"]),
                             {"probe_first", "service_first", "strict_refused", "naive_late"})


class TestCLI(unittest.TestCase):
    def test_cli_compare_no_write(self):
        import io
        import contextlib
        from probe_drill.cli import main
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = main(["compare", "--no-write"])
        self.assertEqual(rc, 0)
        self.assertIn("对比报告", buf.getvalue())

    def test_cli_run_probe_first_json(self):
        import io
        import contextlib
        from probe_drill.cli import main
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = main(["run", "--strategy", "probe-first"])
        self.assertEqual(rc, 0)
        self.assertIn("业务死副本被计健康：0", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
