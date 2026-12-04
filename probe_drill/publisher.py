"""发布器：健康核算、严格业务计数与滚动闸门。

核心安全性质
------------
滚动期间，一个副本可能「进程活着、端口在听，但关键业务请求已经失败」。
发布器用三值证据（HEALTHY / UNHEALTHY / UNKNOWN）+ 认证级别区分：

* ``BUSINESS_CONFIRMED``：逻辑等价的请求探针直接证明业务能力；
* ``PROXY_ONLY``：只有明确降级的进程+端口代理通过——**不计入严格业务健康数量**，
  严格策略下也不承接关键请求流量；
* ``PROCESS_PORT``：当前生效契约本来就是旧的进程+端口契约（先迁服务路线的窗口期），
  此时它被旧发布机制计为健康——演练器据此量化「旧探针把业务死副本算进健康数」的风险；
* ``UNKNOWN``：探针迟到 / 缺证 / 过期 / 跨 epoch——保守地不计健康、不放流量。

``epoch_fencing``：副本升级 / 回滚会 bump epoch，旧 epoch 的探针证据
（包括迟到的旧结果）不能认证新版本，避免「升级前的成功探针」掩盖升级后的故障。
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .model import (
    Certification,
    CompiledPlan,
    Event,
    Fidelity,
    GateVerdict,
    HealthVerdict,
    Observation,
)


@dataclass
class PublisherPolicy:
    freshness_ticks: int = 4          # 观测 exec_tick 超过该年龄视为过期
    epoch_fencing: bool = True        # 升级后旧 epoch 证据无效
    strict_business_count: bool = True  # 业务契约下 PROXY_ONLY 不计业务健康 / 不放流量
    unknown_as_healthy: bool = False  # 反模式对照：缺证当健康（朴素发布器）
    gate_timeout_ticks: int = 6      # 闸门等待探针到齐的最长 tick
    degraded_gate_allowed: bool = True  # DEGRADED 绑定是否允许带补偿条件过闸


@dataclass
class ReplicaHealth:
    node_id: str
    verdict: HealthVerdict
    certification: Certification
    business_dead: bool = False
    failed_step: str | None = None
    reasons: list[str] = field(default_factory=list)
    latest_exec_tick: int | None = None
    plan_fidelity: Fidelity | None = None

    def is_counted_healthy(self, policy: PublisherPolicy) -> bool:
        """是否被发布器计入「健康数量」（闸门配额 / 路由集合）。"""
        if policy.unknown_as_healthy and self.verdict is HealthVerdict.UNKNOWN:
            return True
        if self.verdict is not HealthVerdict.HEALTHY:
            return False
        if self.certification is Certification.BUSINESS:
            return True
        if self.certification is Certification.PROCESS_PORT:
            return True  # 旧契约语义下进程+端口即就绪
        if self.certification is Certification.PROXY:
            return not policy.strict_business_count
        return False


@dataclass
class GateDecision:
    batch: list[str]
    verdict: GateVerdict
    tick: int
    reasons: list[str]
    health: dict[str, ReplicaHealth]
    elapsed: int

    def to_dict(self) -> dict:
        return {
            "batch": self.batch,
            "verdict": self.verdict.value,
            "tick": self.tick,
            "elapsed": self.elapsed,
            "reasons": self.reasons,
            "health": {
                nid: {"verdict": h.verdict.value, "certification": h.certification.value,
                      "business_dead": h.business_dead, "failed_step": h.failed_step,
                      "reasons": h.reasons}
                for nid, h in self.health.items()
            },
        }


class HealthPublisher:
    def __init__(self, policy: PublisherPolicy | None = None,
                 ledger: list[Event] | None = None):
        self.policy = policy or PublisherPolicy()
        self.ledger = ledger if ledger is not None else []
        self.plans: dict[str, CompiledPlan] = {}
        self.latest: dict[str, dict[str, Observation]] = {}
        self.fenced_epoch: dict[str, int] = {}
        self._prev: dict[str, HealthVerdict] = {}
        self.dropped_stale_epoch: int = 0

    # -- 配置与纪元 --------------------------------------------------------
    def install_plans(self, plans: dict[str, CompiledPlan], tick: int,
                      phase: str = "probe") -> None:
        self.plans = dict(plans)
        for nid in plans:
            # 新探针配置需要新样本；清掉旧步骤证据（step_key 重叠也一样）。
            self.latest[nid] = {}
            self._prev.pop(nid, None)
        fids = {p.fidelity.value for p in plans.values()}
        self.ledger.append(Event(
            tick=tick, category="compile",
            message=f"下发探针计划（{phase}）：{len(plans)} 个节点，判定集合={sorted(fids)}",
            verdict=";".join(sorted(fids)),
            data={"plans": {nid: p.to_dict() for nid, p in plans.items()}},
        ))

    def fence_node(self, node_id: str, epoch: int, tick: int, reason: str) -> None:
        """副本发生版本变更： fencing 旧纪元证据。"""
        if self.policy.epoch_fencing:
            self.fenced_epoch[node_id] = epoch
            self.latest[node_id] = {}
            self._prev.pop(node_id, None)
        self.ledger.append(Event(
            tick=tick, category="publish", node_id=node_id,
            message=f"epoch 栅栏：{reason}，副本进入待认证状态（epoch={epoch}）",
            data={"epoch": epoch, "fenced": self.policy.epoch_fencing},
        ))

    def ingest(self, observations: list[Observation], tick: int) -> None:
        for obs in observations:
            floor = self.fenced_epoch.get(obs.node_id, 0)
            if self.policy.epoch_fencing and obs.epoch < floor:
                self.dropped_stale_epoch += 1
                self.ledger.append(Event(
                    tick=tick, category="probe", node_id=obs.node_id, verdict="stale_epoch",
                    message=(f"迟到的旧纪元探针 {obs.step_key}（exec@{obs.exec_tick}, "
                             f"epoch={obs.epoch}）到达，被 epoch 栅栏丢弃，不用于认证当前版本"),
                    data={"step_key": obs.step_key, "exec_tick": obs.exec_tick,
                          "arrive_tick": obs.arrive_tick, "epoch": obs.epoch, "floor": floor},
                ))
                continue
            bucket = self.latest.setdefault(obs.node_id, {})
            old = bucket.get(obs.step_key)
            if old is None or obs.exec_tick >= old.exec_tick:
                bucket[obs.step_key] = obs

    # -- 健康推导 ----------------------------------------------------------
    def evaluate(self, node_id: str, tick: int) -> ReplicaHealth:
        plan = self.plans.get(node_id)
        if plan is None:
            return ReplicaHealth(node_id, HealthVerdict.UNKNOWN, Certification.NONE,
                                 reasons=["未安装探针计划"])

        bucket = self.latest.get(node_id, {})
        reasons: list[str] = []
        failures: list[Observation] = []
        missing: list[str] = []
        newest_exec: int | None = None

        for step in plan.steps:
            obs = bucket.get(step.key)
            if obs is None:
                # 朴素反模式：缺证当健康（不等待迟到探针）；严格策略下记 UNKNOWN。
                if not self.policy.unknown_as_healthy:
                    missing.append(f"{step.key}: 尚无到达的观测（探针迟到/未执行）")
                continue
            if newest_exec is None or obs.exec_tick > newest_exec:
                newest_exec = obs.exec_tick
            age = tick - obs.exec_tick
            if age > self.policy.freshness_ticks:
                if not self.policy.unknown_as_healthy:
                    missing.append(f"{step.key}: 观测过期（exec@{obs.exec_tick}, age={age}）")
                continue
            if not obs.ok:
                failures.append(obs)

        business_dead = any(
            o.step_key.startswith("request:") for o in failures
        )
        failed_step = failures[0].step_key if failures else None

        if failures:
            h = ReplicaHealth(
                node_id, HealthVerdict.UNHEALTHY, Certification.NONE,
                business_dead=business_dead, failed_step=failed_step,
                reasons=[f"{o.step_key} 探针失败：{o.detail}" for o in failures],
                latest_exec_tick=newest_exec, plan_fidelity=plan.fidelity,
            )
        elif missing:
            h = ReplicaHealth(
                node_id, HealthVerdict.UNKNOWN, Certification.NONE,
                reasons=missing, latest_exec_tick=newest_exec,
                plan_fidelity=plan.fidelity,
            )
        else:
            if plan.assurance == "process_port":
                cert = Certification.PROCESS_PORT
            elif plan.fidelity is Fidelity.EQUIVALENT:
                cert = Certification.BUSINESS
            else:
                cert = Certification.PROXY
            h = ReplicaHealth(
                node_id, HealthVerdict.HEALTHY, cert,
                latest_exec_tick=newest_exec, plan_fidelity=plan.fidelity,
                reasons=[f"全部 {len(plan.steps)} 个探针步骤新鲜通过（{cert.value}）"],
            )

        prev = self._prev.get(node_id)
        if prev is not None and prev != h.verdict:
            self.ledger.append(Event(
                tick=tick, category="publish", node_id=node_id,
                verdict=h.verdict.value,
                message=f"健康状态迁移 {prev.value} -> {h.verdict.value}"
                        + (f"（业务能力丢失：{failed_step}）" if business_dead else ""),
                data={"certification": h.certification.value,
                      "failed_step": failed_step, "reasons": h.reasons},
            ))
        self._prev[node_id] = h.verdict
        return h

    def snapshot(self, tick: int) -> dict[str, ReplicaHealth]:
        return {nid: self.evaluate(nid, tick) for nid in self.plans}

    def counted_healthy(self, tick: int) -> dict[str, ReplicaHealth]:
        """当前被计入健康数量的副本（闸门配额 + 路由使用同一口径）。"""
        return {nid: h for nid, h in self.snapshot(tick).items()
                if h.is_counted_healthy(self.policy)}

    def routable_nodes(self, tick: int) -> list[str]:
        """流量路由器可发送关键业务请求的副本（即发布器认可的健康集合）。"""
        return sorted(self.counted_healthy(tick).keys())

    # -- 滚动闸门 ----------------------------------------------------------
    def gate(self, batch: list[str], batch_start_tick: int, tick: int) -> GateDecision:
        health = {nid: self.evaluate(nid, tick) for nid in batch}
        elapsed = tick - batch_start_tick
        reasons: list[str] = []

        unhealthy = [n for n, h in health.items() if h.verdict is HealthVerdict.UNHEALTHY]
        unknown = [n for n, h in health.items() if h.verdict is HealthVerdict.UNKNOWN]
        proxy_only = [n for n, h in health.items()
                      if h.verdict is HealthVerdict.HEALTHY
                      and h.certification is Certification.PROXY]
        business_ok = [n for n, h in health.items()
                       if h.verdict is HealthVerdict.HEALTHY
                       and h.certification is Certification.BUSINESS]
        pp_ok = [n for n, h in health.items()
                 if h.verdict is HealthVerdict.HEALTHY
                 and h.certification is Certification.PROCESS_PORT]

        if unhealthy:
            dead = [n for n in unhealthy if health[n].business_dead]
            reasons.append(
                f"批次 {batch} 出现确认失败探针：{unhealthy}"
                + (f"，其中业务能力丢失：{dead}" if dead else "")
            )
            verdict = GateVerdict.BLOCK
        elif unknown:
            detail = "; ".join(f"{n}: {health[n].reasons[0]}" for n in unknown)
            if elapsed >= self.policy.gate_timeout_ticks:
                reasons.append(f"批次 {batch} 等待探针到齐超时（{elapsed} ticks）：{detail}")
                verdict = GateVerdict.BLOCK
            else:
                reasons.append(f"批次 {batch} 探针证据未到齐，继续等待（elapsed={elapsed}）：{detail}")
                verdict = GateVerdict.HOLD
        elif proxy_only:
            reasons.append(
                f"批次 {batch} 中 {proxy_only} 仅有进程+端口代理通过（明确降级），"
                "无请求级业务证据；按补偿策略"
                + ("允许带条件过闸（降级副本不纳入严格业务路由）"
                   if self.policy.degraded_gate_allowed else "拒绝过闸")
            )
            verdict = GateVerdict.DEGRADED_GO if self.policy.degraded_gate_allowed else GateVerdict.BLOCK
        else:
            if business_ok or pp_ok:
                reasons.append(f"批次 {batch} 全部副本证据充分且通过（{business_ok or pp_ok}）")
                verdict = GateVerdict.GO
            else:  # 理论不可达
                reasons.append(f"批次 {batch} 无可用健康结论")
                verdict = GateVerdict.HOLD

        decision = GateDecision(batch=list(batch), verdict=verdict, tick=tick,
                                reasons=reasons, health=health, elapsed=elapsed)
        self.ledger.append(Event(
            tick=tick, category="gate", node_id=None, verdict=verdict.value,
            message="闸门判定 " + verdict.value + "：" + " | ".join(reasons),
            data=decision.to_dict(),
        ))
        return decision

    # -- 发布总体评估 ------------------------------------------------------
    def assess_release(self, tick: int, critical_request: str) -> tuple[Fidelity, list[str]]:
        """对当前整队观测做发布级评估，返回三态判定与原因。"""
        snap = self.snapshot(tick)
        blocked: list[str] = []
        degraded: list[str] = []
        equivalent: list[str] = []
        for nid, h in snap.items():
            plan = self.plans.get(nid)
            if h.verdict is HealthVerdict.UNHEALTHY:
                if h.business_dead:
                    blocked.append(
                        f"{nid}: 请求探针确认 {critical_request} 业务能力丢失"
                        f"（{h.failed_step}），进程/端口可能仍正常——不能发布")
                else:
                    blocked.append(f"{nid}: 探针确认失败（{h.failed_step}），不能发布")
            elif h.verdict is HealthVerdict.UNKNOWN:
                blocked.append(f"{nid}: 健康证据不足（探针迟到/过期），不能宣称发布成功")
            elif h.certification is Certification.PROXY:
                degraded.append(f"{nid}: 仅进程+端口代理证据（明确降级）")
            elif h.certification in (Certification.BUSINESS, Certification.PROCESS_PORT):
                equivalent.append(nid)
        if blocked:
            return Fidelity.BLOCKED, blocked
        if degraded:
            return Fidelity.DEGRADED, degraded + [f"逻辑等价覆盖副本：{equivalent}"]
        return Fidelity.EQUIVALENT, [f"全部 {len(equivalent)} 个副本具备与契约等价的新鲜通过证据"]
