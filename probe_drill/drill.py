"""离散时钟发布演练引擎。

一条演练路线在每个 tick 依次执行：

1. 动作阶段：批次升级 / 探针计划换发 / 回滚（升级会 bump 副本 epoch 并栅栏旧证据）；
2. 探针阶段：按当前生效的编译计划对地面真值执行检查，观测进总线；
3. 交付阶段：总线交付所有 ``arrive_tick <= t`` 的迟到观测；
4. 发布控制阶段：三值健康快照 -> 滚动闸门 / 换探针后评估 -> GO/HOLD/BLOCK；
   BLOCK 即调度回滚；
5. 流量阶段：路由器只把关键业务请求发给发布器认可的健康集合，按地面真值计成败；
6. 核算阶段：统计「地面真值已失去业务能力、却被发布器计入健康」的副本-tick（核心安全指标）。
"""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from typing import Any

from .bus import ObservationBus
from .compiler import compile_fleet, overall_fidelity
from .model import (
    CompilePolicy,
    DrillOutcome,
    Event,
    Fidelity,
    GateVerdict,
    HealthVerdict,
    Strategy,
)
from .publisher import HealthPublisher, PublisherPolicy
from .scenarios import Scenario, mixed_generation_late_scenario
from .world import World


@dataclass
class DrillReport:
    strategy: str
    scenario: str
    outcome: str
    ticks: int
    publisher_policy: dict[str, Any]
    compile_policy: dict[str, Any]
    first_upgrade_tick: int | None = None
    first_detect_tick: int | None = None
    detection_delay_ticks: int | None = None
    swap_tick: int | None = None
    rollback_start_tick: int | None = None
    recovered_tick: int | None = None
    batches_total: int = 0
    batches_upgraded: int = 0
    batches_gated: int = 0
    traffic_window_ticks: int = 0
    requests_offered: int = 0
    requests_routed: int = 0
    requests_failed: int = 0
    requests_dropped: int = 0
    misclassified_business_dead_node_ticks: int = 0
    misclass_samples: list[dict[str, Any]] = field(default_factory=list)
    compiler_verdicts: dict[str, int] = field(default_factory=dict)
    compiled_plans: dict[str, Any] = field(default_factory=dict)
    bootstrap_plans: dict[str, Any] = field(default_factory=dict)
    gate_decisions: list[dict[str, Any]] = field(default_factory=list)
    verdict_ledger_counts: dict[str, int] = field(default_factory=dict)
    series: list[dict[str, Any]] = field(default_factory=list)
    events: list[dict[str, Any]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {k: getattr(self, k) for k in self.__dataclass_fields__}


@dataclass
class Comparison:
    scenario_name: str
    probe_first: DrillReport
    service_first: DrillReport
    strict_refused: DrillReport
    naive_late: DrillReport


class DrillEngine:
    def __init__(self, scenario: Scenario, strategy: Strategy,
                 publisher_policy: PublisherPolicy | None = None,
                 compile_policy: CompilePolicy | None = None):
        self.scn = scenario
        self.strategy = strategy if isinstance(strategy, Strategy) else Strategy(strategy)
        self.ppolicy = publisher_policy or PublisherPolicy()
        self.cpolicy = compile_policy or CompilePolicy()

        self.ledger: list[Event] = []
        self.world = World(scenario.profiles)
        self.bus = ObservationBus(dict(scenario.late_delays))
        self.pub = HealthPublisher(self.ppolicy, self.ledger)
        self.critical = scenario.new_contract.critical_request or "business.order"

        # 调度状态
        self.phase = "init"
        self.upgrade_due_tick = (
            scenario.swap_settle_ticks
            if self.strategy is Strategy.PROBE_FIRST
            else scenario.service_first_start_tick
        )
        self.metric_start = self.upgrade_due_tick
        self.next_batch_idx = 0
        self.active_batch: int | None = None
        self.batch_start: dict[int, int] = {}
        self.gated_batches: set[int] = set()
        self.upgraded_batches: set[int] = set()
        self.target_nodes: set[str] = set()
        self.swap_due_tick: int | None = None
        self.swap_tick: int | None = None
        self.rollback_due_tick: int | None = None
        self.rollback_nodes: list[str] = []
        self.rollback_start_tick: int | None = None
        self.recovered_tick: int | None = None

        # 结果指标
        self.outcome = DrillOutcome.COMPLETED
        self.refused = False
        self.first_upgrade_tick: int | None = None
        self.first_detect_tick: int | None = None
        self.gate_decisions: list[dict[str, Any]] = []
        self.series: list[dict[str, Any]] = []
        self.misclass = 0
        self.misclass_samples: list[dict[str, Any]] = []
        self.traffic = dict(offered=0, routed=0, failed=0, dropped=0)
        self.compiled_plans: dict[str, Any] = {}
        self.bootstrap_plans: dict[str, Any] = {}
        self.compiler_verdicts: dict[str, int] = {}
        self._tick_traffic = dict(offered=0, routed=0, failed=0, dropped=0)
        self._routable_now: list[str] = []

    # ------------------------------------------------------------------ run
    def run(self) -> DrillReport:
        self._bootstrap()
        if self.refused:
            return self._build_report(ticks=0)
        for t in range(self.scn.horizon_ticks + 1):
            self._action_phase(t)
            self._probe_phase(t)
            self._delivery_phase(t)
            self._control_phase(t)
            self._traffic_phase(t)
            self._record_series(t)
        return self._build_report(ticks=self.scn.horizon_ticks)

    # ------------------------------------------------------------- bootstrap
    def _bootstrap(self) -> None:
        if self.strategy is Strategy.PROBE_FIRST:
            plans = compile_fleet(self.scn.new_contract, self.scn.profiles, self.cpolicy)
            self.compiled_plans = {n: p.to_dict() for n, p in plans.items()}
            self.compiler_verdicts = dict(Counter(p.fidelity.value for p in plans.values()))
            overall = overall_fidelity(plans)
            if overall is Fidelity.BLOCKED and any(not p.deployable for p in plans.values()):
                self.refused = True
                self.outcome = DrillOutcome.REFUSED
                self.ledger.append(Event(
                    tick=0, category="report", verdict=Fidelity.BLOCKED.value,
                    message=("规划期判定 CANNOT_RELEASE：严格策略下存在无可用探针的绑定，"
                              "探针更换与服务迁移均不执行"),
                    data={"compiler_verdicts": self.compiler_verdicts},
                ))
                return
            self.pub.install_plans(
                plans, 0,
                phase="先换探针：按节点能力编译并下发 v2 业务请求探针",
            )
            self.phase = "settle"
        else:
            old_plans = compile_fleet(self.scn.old_contract, self.scn.profiles, CompilePolicy())
            self.bootstrap_plans = {n: p.to_dict() for n, p in old_plans.items()}
            self.pub.install_plans(
                old_plans, 0,
                phase="先迁服务：集群维持旧版「进程+端口」组合探针",
            )
            self.phase = "rollout"

    # ------------------------------------------------------------ action phase
    def _action_phase(self, t: int) -> None:
        # 回滚优先
        if self.rollback_due_tick == t and self.rollback_nodes:
            for nid in self.rollback_nodes:
                epoch = self.world.rollback(nid, t)
                self.pub.fence_node(nid, epoch, t,
                                    "发布器判定不能发布，演练执行回滚到已知良好 v1")
            self.rollback_start_tick = t
            self.rollback_due_tick = None
            self.phase = "rollback_settle"
            self.ledger.append(Event(
                tick=t, category="remediation",
                message=f"回滚批次：{sorted(self.rollback_nodes)} -> v1（共 {len(self.rollback_nodes)} 副本）",
                data={"nodes": sorted(self.rollback_nodes)},
            ))
            return

        # 服务-first：迁移完成后换探针
        if self.swap_due_tick == t:
            self._do_probe_swap(t)
            return

        # 批次升级
        if (self.upgrade_due_tick == t
                and self.next_batch_idx < len(self.scn.batches)):
            idx = self.next_batch_idx
            batch = list(self.scn.batches[idx])
            for nid in batch:
                epoch = self.world.upgrade(
                    nid, self.scn.target_version, t,
                    breaks_requests=self.scn.broken_requests,
                )
                self.pub.fence_node(
                    nid, epoch, t,
                    f"滚动迁移批次 {idx + 1}/{len(self.scn.batches)}：{nid} -> {self.scn.target_version}",
                )
                self.target_nodes.add(nid)
            self.batch_start[idx] = t
            self.upgraded_batches.add(idx)
            self.active_batch = idx
            if self.first_upgrade_tick is None:
                self.first_upgrade_tick = t
            self.ledger.append(Event(
                tick=t, category="rollout",
                message=(f"升级批次 {idx + 1}：{batch} -> {self.scn.target_version}；"
                         f"故障脚本注入：{self.scn.broken_requests} 请求失败，"
                         "进程存活且端口监听（旧探针视角仍健康）"),
                data={"batch_index": idx, "batch": batch},
            ))
            self.upgrade_due_tick = None

    def _do_probe_swap(self, t: int) -> None:
        plans = compile_fleet(self.scn.new_contract, self.scn.profiles, self.cpolicy)
        self.compiled_plans = {n: p.to_dict() for n, p in plans.items()}
        self.compiler_verdicts = dict(Counter(p.fidelity.value for p in plans.values()))
        overall = overall_fidelity(plans)
        self.swap_due_tick = None
        self.swap_tick = t
        self.pub.install_plans(
            plans, t,
            phase="先迁服务已完成：此时才按能力下发 v2 业务请求探针",
        )
        self.phase = "verify_new_probes"
        self.ledger.append(Event(
            tick=t, category="compile", verdict=overall.value,
            message=f"换探针编译完成，整队判定 {overall.value}：{self.compiler_verdicts}",
        ))
        if overall is Fidelity.BLOCKED and any(not p.deployable for p in plans.values()):
            self.outcome = DrillOutcome.BLOCKED_ROLLED_BACK
            self._schedule_rollback(t + 1)

    # ------------------------------------------------------------ probe phase
    def _probe_phase(self, t: int) -> None:
        for nid, plan in self.pub.plans.items():
            epoch = self.world[nid].epoch
            for step in plan.steps:
                ok, detail = self.world.evaluate_step(nid, step)
                self.bus.emit(nid, step.key, exec_tick=t, epoch=epoch,
                              ok=ok, detail=detail)

    def _delivery_phase(self, t: int) -> None:
        due = self.bus.drain(t)
        if due:
            self.pub.ingest(due, t)

    # ----------------------------------------------------------- control phase
    def _control_phase(self, t: int) -> None:
        if self.phase == "rollback_settle":
            self._check_recovery(t)
            return

        if self.active_batch is not None and self.active_batch not in self.gated_batches:
            idx = self.active_batch
            decision = self.pub.gate(
                list(self.scn.batches[idx]), self.batch_start[idx], t)
            self.gate_decisions.append(decision.to_dict())
            if decision.verdict in (GateVerdict.GO, GateVerdict.DEGRADED_GO):
                self.gated_batches.add(idx)
                self.active_batch = None
                self._on_batch_gated(idx, t, decision)
            elif decision.verdict is GateVerdict.BLOCK:
                self._on_gate_block(t, decision)
            # HOLD：等下一 tick 的迟到观测
            return

        if self.phase == "await_swap":
            return  # 等待 swap_due_tick

        if self.phase == "verify_new_probes":
            self._verify_after_swap(t)
            return

        if self.phase == "rollout_done":
            # 安全网：换探针路线全部批次过闸后的持续评估（收敛期 settle 不评估，
            # 因为此时探针刚下发、迟到证据到齐前 UNKNOWN 是预期状态）。
            snap = self.pub.snapshot(t)
            self._mark_detect(t, snap)
            verdict, reasons = self.pub.assess_release(t, self.critical)
            if verdict is Fidelity.BLOCKED and self.rollback_due_tick is None \
                    and self.rollback_start_tick is None:
                self.outcome = DrillOutcome.BLOCKED_ROLLED_BACK
                self.ledger.append(Event(
                    tick=t, category="report", verdict=Fidelity.BLOCKED.value,
                    message="持续评估判定 CANNOT_RELEASE：" + "；".join(reasons[:3]),
                ))
                self._schedule_rollback(t + 1)

    def _on_batch_gated(self, idx: int, t: int, decision) -> None:
        self.ledger.append(Event(
            tick=t, category="gate", verdict=decision.verdict.value,
            message=f"批次 {idx + 1} 过闸（{decision.verdict.value}），累计 gated={len(self.gated_batches)}",
        ))
        if idx + 1 < len(self.scn.batches):
            self.next_batch_idx = idx + 1
            self.upgrade_due_tick = t + 1
            self.phase = "rollout"
            return
        # 最后一批
        if self.strategy is Strategy.SERVICE_FIRST:
            self.phase = "await_swap"
            self.swap_due_tick = t + self.scn.post_migration_swap_delay
            self.ledger.append(Event(
                tick=t, category="rollout",
                message=(f"全部 {len(self.scn.batches)} 批服务迁移在旧进程+端口口径下完成；"
                         f"将于 t={self.swap_due_tick} 换探针"),
            ))
        else:
            self.phase = "rollout_done"
            if self.ppolicy.unknown_as_healthy:
                # 朴素反模式：闸门被「缺证即健康」放行，后续持续评估仍会抓到确认失败。
                self.outcome = DrillOutcome.COMPLETED
                self.ledger.append(Event(
                    tick=t, category="report", verdict="go",
                    message=("先换探针路线：朴素记账策略把迟到/缺失证据当健康，"
                             "全部批次被闸门放行；业务故障将由后续持续评估兜底发现并回滚"),
                ))
            else:
                self.outcome = DrillOutcome.COMPLETED
                self.ledger.append(Event(
                    tick=t, category="report", verdict=Fidelity.EQUIVALENT.value,
                    message="先换探针路线：所有批次在业务探针闸门保护下完成，未出现业务能力丢失",
                ))

    def _on_gate_block(self, t: int, decision) -> None:
        if self.first_detect_tick is None:
            if any(h.business_dead for h in decision.health.values()):
                self.first_detect_tick = t
        self.outcome = DrillOutcome.BLOCKED_ROLLED_BACK
        self.ledger.append(Event(
            tick=t, category="report", verdict=Fidelity.BLOCKED.value,
            message=("滚动闸门判定 CANNOT_RELEASE：停止后续批次，"
                     f"已升级批次 {sorted(self.target_nodes)} 准备回滚"),
        ))
        self._schedule_rollback(t + 1)

    def _verify_after_swap(self, t: int) -> None:
        snap = self.pub.snapshot(t)
        self._mark_detect(t, snap)
        dead_confirmed = [n for n, h in snap.items()
                          if h.verdict is HealthVerdict.UNHEALTHY and h.business_dead]
        if dead_confirmed:
            self.outcome = DrillOutcome.BLOCKED_ROLLED_BACK
            self.ledger.append(Event(
                tick=t, category="report", verdict=Fidelity.BLOCKED.value,
                message=(f"换探针后请求级探针确认业务能力丢失 {dead_confirmed}；"
                         "旧进程+端口探针在迁移窗口内曾把这些副本计为健康——CANNOT_RELEASE，触发回滚"),
                data={"dead_confirmed": dead_confirmed},
            ))
            self._schedule_rollback(t + 1)
            return
        elapsed = t - (self.swap_tick if self.swap_tick is not None else t)
        unknown = [n for n, h in snap.items() if h.verdict is HealthVerdict.UNKNOWN]
        if unknown and elapsed < self.ppolicy.gate_timeout_ticks:
            return  # 部分探针迟到：保守等待，UNKNOWN 不计健康
        verdict, reasons = self.pub.assess_release(t, self.critical)
        if verdict is Fidelity.BLOCKED:
            self.outcome = DrillOutcome.BLOCKED_ROLLED_BACK
            self.ledger.append(Event(
                tick=t, category="report", verdict=Fidelity.BLOCKED.value,
                message="换探针验证超时 / 证据不足，判定 CANNOT_RELEASE：" + "；".join(reasons[:3]),
            ))
            self._schedule_rollback(t + 1)
        elif elapsed >= self.ppolicy.gate_timeout_ticks:
            self.phase = "verification_done"
            self.outcome = DrillOutcome.COMPLETED
            self.ledger.append(Event(
                tick=t, category="report", verdict=verdict.value,
                message=f"换探针后验证结束，发布评估={verdict.value}",
            ))

    def _check_recovery(self, t: int) -> None:
        if self.recovered_tick is not None or not self.rollback_nodes:
            return
        snap = {n: self.pub.evaluate(n, t) for n in self.rollback_nodes}
        if all(h.verdict is HealthVerdict.HEALTHY for h in snap.values()):
            self.recovered_tick = t
            self.ledger.append(Event(
                tick=t, category="remediation",
                message=f"回滚后 {len(self.rollback_nodes)} 个副本的探针全部恢复通过，业务能力恢复",
                data={"nodes": self.rollback_nodes},
            ))

    def _schedule_rollback(self, due_tick: int) -> None:
        nodes = sorted(self.target_nodes)
        if not nodes:
            # 没有任何已升级副本时不存在回滚对象（例如探针刚下发的收敛窗口）。
            return
        self.rollback_due_tick = due_tick
        self.rollback_nodes = nodes
        self.phase = "rollback_pending"

    def _mark_detect(self, t: int, snap: dict) -> None:
        if self.first_detect_tick is None and any(h.business_dead for h in snap.values()):
            self.first_detect_tick = t

    # ----------------------------------------------------------- traffic phase
    def _traffic_phase(self, t: int) -> None:
        self._tick_traffic = dict(offered=0, routed=0, failed=0, dropped=0)
        self._routable_now = []
        if t < self.metric_start:
            return
        routable = self.pub.routable_nodes(t)
        self._routable_now = routable
        load = self.scn.load_per_tick
        cap = self.scn.capacity_per_replica
        # 交错填充容量槽，使请求在可路由副本间尽量均匀。
        slots: list[str] = []
        for _ in range(cap):
            slots.extend(routable)
        routed = failed = dropped = 0
        for i in range(load):
            if i < len(slots):
                nid = slots[i]
                routed += 1
                capable = self.world.replicas[nid].request_capability.get(self.critical, False)
                if not capable:
                    failed += 1
            else:
                dropped += 1
        self._tick_traffic = dict(offered=load, routed=routed, failed=failed, dropped=dropped)
        for k in self.traffic:
            self.traffic[k] += self._tick_traffic[k]

        # 核心安全核算：地面真值业务已死、却被发布器计入健康数量的副本-tick。
        dead_nodes = self.world.business_dead_nodes(self.critical)
        mis = 0
        for nid in dead_nodes:
            h = self.pub.evaluate(nid, t)
            if h.is_counted_healthy(self.ppolicy):
                mis += 1
                if len(self.misclass_samples) < 40:
                    self.misclass_samples.append({
                        "tick": t, "node": nid,
                        "verdict": h.verdict.value,
                        "certification": h.certification.value,
                    })
        self.misclass += mis

    def _record_series(self, t: int) -> None:
        snap = self.pub.snapshot(t)
        verdict_counts = Counter(h.verdict.value for h in snap.values())
        cert_counts = Counter(h.certification.value for h in snap.values())
        self.series.append({
            "tick": t,
            "phase": self.phase,
            "routable": len(self._routable_now),
            "healthy": verdict_counts.get("healthy", 0),
            "unhealthy": verdict_counts.get("unhealthy", 0),
            "unknown": verdict_counts.get("unknown", 0),
            "business_confirmed": cert_counts.get("business_confirmed", 0),
            "proxy_only": cert_counts.get("proxy_only", 0),
            "process_port_healthy": cert_counts.get("process_port", 0),
            **self._tick_traffic,
            "misclassified_dead": sum(
                1 for s in self.misclass_samples if s["tick"] == t),
        })

    # --------------------------------------------------------------- report
    def _build_report(self, ticks: int) -> DrillReport:
        ledger_counts = dict(Counter(e.verdict for e in self.ledger if e.verdict))
        window = max(0, ticks - self.metric_start + 1) if not self.refused else 0
        delay = None
        if self.first_upgrade_tick is not None and self.first_detect_tick is not None:
            delay = self.first_detect_tick - self.first_upgrade_tick
        notes: list[str] = []
        if self.outcome is DrillOutcome.REFUSED:
            notes.append("编译/规划期即判定不能发布，未发生任何滚动变更。")
        elif self.outcome is DrillOutcome.BLOCKED_ROLLED_BACK:
            notes.append("演练中触发 CANNOT_RELEASE 闸门/评估，已执行回滚；"
                        "misclassified_business_dead_node_ticks 是核心安全指标。")
        else:
            notes.append("全部批次在当前探针口径下推进完成。")
        if self.ppolicy.unknown_as_healthy:
            notes.append("本次使用朴素对照策略：缺失/迟到证据按健康处理。")
        return DrillReport(
            strategy=self.strategy.value,
            scenario=self.scn.name,
            outcome=self.outcome.value,
            ticks=ticks,
            publisher_policy={
                "freshness_ticks": self.ppolicy.freshness_ticks,
                "epoch_fencing": self.ppolicy.epoch_fencing,
                "strict_business_count": self.ppolicy.strict_business_count,
                "unknown_as_healthy": self.ppolicy.unknown_as_healthy,
                "gate_timeout_ticks": self.ppolicy.gate_timeout_ticks,
                "degraded_gate_allowed": self.ppolicy.degraded_gate_allowed,
            },
            compile_policy={
                "allow_degraded_fallback": self.cpolicy.allow_degraded_fallback,
                "deny_degraded_for_release": self.cpolicy.deny_degraded_for_release,
            },
            first_upgrade_tick=self.first_upgrade_tick,
            first_detect_tick=self.first_detect_tick,
            detection_delay_ticks=delay,
            swap_tick=self.swap_tick,
            rollback_start_tick=self.rollback_start_tick,
            recovered_tick=self.recovered_tick,
            batches_total=len(self.scn.batches),
            batches_upgraded=len(self.upgraded_batches),
            batches_gated=len(self.gated_batches),
            traffic_window_ticks=window,
            requests_offered=self.traffic["offered"],
            requests_routed=self.traffic["routed"],
            requests_failed=self.traffic["failed"],
            requests_dropped=self.traffic["dropped"],
            misclassified_business_dead_node_ticks=self.misclass,
            misclass_samples=list(self.misclass_samples),
            compiler_verdicts=self.compiler_verdicts,
            compiled_plans=self.compiled_plans,
            bootstrap_plans=self.bootstrap_plans,
            gate_decisions=self.gate_decisions,
            verdict_ledger_counts=ledger_counts,
            series=self.series,
            events=[e.to_dict() for e in self.ledger],
            notes=notes,
        )


def run_drill(strategy: Strategy | str,
              scenario: Scenario | None = None,
              publisher_policy: PublisherPolicy | None = None,
              compile_policy: CompilePolicy | None = None) -> DrillReport:
    """运行单次演练。"""
    scenario = scenario or mixed_generation_late_scenario()
    engine = DrillEngine(scenario, strategy, publisher_policy, compile_policy)
    return engine.run()


def run_comparison() -> Comparison:
    """运行题目要求的完整验证组合：

    1. 两代混跑 + 部分探针迟到的 canonical 场景；
    2. 先换探针 vs 先迁服务；
    3. 严格策略下编译期 CANNOT_RELEASE 对照；
    4. 朴素「缺证即健康」记账对照（量化迟到探针下的误算风险）。
    """
    scn = mixed_generation_late_scenario()
    probe_first = run_drill(Strategy.PROBE_FIRST, scn)
    service_first = run_drill(Strategy.SERVICE_FIRST, scn)
    strict_refused = run_drill(
        Strategy.PROBE_FIRST, scn,
        compile_policy=CompilePolicy(deny_degraded_for_release=True),
    )
    naive_late = run_drill(
        Strategy.PROBE_FIRST, scn,
        publisher_policy=PublisherPolicy(
            unknown_as_healthy=True,
            epoch_fencing=False,
            strict_business_count=False,
        ),
    )
    return Comparison(
        scenario_name=scn.name,
        probe_first=probe_first,
        service_first=service_first,
        strict_refused=strict_refused,
        naive_late=naive_late,
    )
