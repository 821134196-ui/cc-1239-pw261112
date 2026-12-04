"""探针编译器：把逻辑就绪契约按节点能力 lowered 为具体探针计划。

编译判定（Fidelity）
--------------------
* ``LOGICALLY_EQUIVALENT`` 逻辑等价：契约要求的每一项（进程 / 端口 / 每一类请求）
  都有该节点运行时可执行、且语义直接对应的探针步骤覆盖。
* ``EXPLICIT_DEGRADATION`` 明确降级：契约要求请求级探测，但节点是旧代能力、
  跑不了请求探针；编译器显式回退到「进程 + 端口」组合表达就绪，
  并把未覆盖的请求类登记为 ``uncovered_requests`` 与缺口说明。
  降级不是悄悄替换——发布器据此把该副本排除在严格业务健康计数之外。
* ``CANNOT_RELEASE`` 不能发布：严格策略禁止降级回退，或连进程+端口代理都无法表达。
"""
from __future__ import annotations

from .model import (
    CompilePolicy,
    CompiledPlan,
    CompiledStep,
    Fidelity,
    NodeProfile,
    ProbeKind,
    ReadinessContract,
)


def _process_port_step(contract: ReadinessContract) -> CompiledStep:
    return CompiledStep(
        key="process_port",
        kind=ProbeKind.PROCESS_PORT,
        target=f"process={contract.service_name} AND port={contract.port}",
        faithful=True,
        expectation={"process_alive": True, "port_listening": True},
    )


def _request_step(request_class: str) -> CompiledStep:
    return CompiledStep(
        key=f"request:{request_class}",
        kind=ProbeKind.REQUEST,
        target=f"REQUEST class={request_class}",
        request_class=request_class,
        faithful=True,
        expectation={"request_class": request_class, "accepts": True},
    )


def compile_plan(contract: ReadinessContract,
                  profile: NodeProfile,
                  policy: CompilePolicy | None = None) -> CompiledPlan:
    """为单个节点编译探针计划。纯函数，便于测试与审计。"""
    policy = policy or CompilePolicy()
    kinds = profile.supported_kinds

    can_process_port = (
        ProbeKind.PROCESS_PORT in kinds
        or (ProbeKind.PROCESS in kinds and ProbeKind.PORT in kinds)
    )

    # ---- 经典契约：就绪语义本身就是进程+端口组合 -----------------------
    if not contract.request_classes:
        if not (contract.require_process and contract.port is not None):
            # 契约没有进程/端口要求又没有请求要求——空契约，给一个恒真占位不合适，
            # 这里按「无法表达任何就绪证据」处理为 BLOCKED。
            return CompiledPlan(
                node_id=profile.node_id,
                contract_name=contract.name,
                assurance=contract.assurance,
                steps=(),
                fidelity=Fidelity.BLOCKED,
                rationale="契约未定义任何可观测的就绪条件，编译器拒绝生成空探针计划。",
                deployable=False,
            )
        if can_process_port:
            steps = (_process_port_step(contract),)
            return CompiledPlan(
                node_id=profile.node_id,
                contract_name=contract.name,
                assurance=contract.assurance,
                steps=steps,
                fidelity=Fidelity.EQUIVALENT,
                covered_requests=(),
                uncovered_requests=(),
                rationale=(
                    "经典就绪契约仅要求进程存活且端口监听；"
                    f"{profile.generation.value} 节点的进程+端口组合探针与契约语义一一对应。"
                ),
            )
        return CompiledPlan(
            node_id=profile.node_id,
            contract_name=contract.name,
            assurance=contract.assurance,
            steps=(),
            fidelity=Fidelity.BLOCKED,
            rationale=f"{profile.node_id} 的能力集 {sorted(k.value for k in kinds)} 无法表达进程+端口就绪。",
            deployable=False,
        )

    # ---- 业务契约：除进程/端口外，还要求能接某类请求 -------------------
    steps: list[CompiledStep] = []
    covered: list[str] = []
    uncovered: list[str] = []

    # 进程+端口是基础廉价检查，同时也是旧节点唯一可用的代理表达。
    if contract.require_process and contract.port is not None and can_process_port:
        steps.append(_process_port_step(contract))
    elif contract.require_process or contract.port is not None:
        # 契约要求了进程/端口，但节点连组合都表达不了。
        return CompiledPlan(
            node_id=profile.node_id,
            contract_name=contract.name,
            assurance=contract.assurance,
            steps=tuple(steps),
            fidelity=Fidelity.BLOCKED,
            uncovered_requests=tuple(contract.request_classes),
            rationale="节点缺少进程/端口探针能力，基础就绪条件无法观测。",
            deployable=False,
        )

    for rc in contract.request_classes:
        if ProbeKind.REQUEST in kinds and rc in profile.supported_requests:
            steps.append(_request_step(rc))
            covered.append(rc)
        else:
            uncovered.append(rc)

    if not uncovered:
        return CompiledPlan(
            node_id=profile.node_id,
            contract_name=contract.name,
            assurance=contract.assurance,
            steps=tuple(steps),
            fidelity=Fidelity.EQUIVALENT,
            covered_requests=tuple(covered),
            uncovered_requests=(),
            rationale=(
                "契约的每一类请求都由节点的请求级探针直接执行验证，"
                "叠加进程+端口基础检查；编译计划与业务就绪契约逻辑等价。"
            ),
        )

    # 有请求类无法忠实覆盖 -> 考虑显式降级到进程+端口代理。
    gap = ", ".join(uncovered)
    if policy.deny_degraded_for_release or not policy.allow_degraded_fallback:
        return CompiledPlan(
            node_id=profile.node_id,
            contract_name=contract.name,
            assurance=contract.assurance,
            steps=tuple(steps),  # 仅基础步骤，缺少关键请求证据
            fidelity=Fidelity.BLOCKED,
            covered_requests=tuple(covered),
            uncovered_requests=tuple(uncovered),
            rationale=(
                f"节点 {profile.node_id}（{profile.generation.value}）不支持请求类 [{gap}] 的探针，"
                "且发布策略禁止降级到进程+端口代理；该绑定不能发布。"
            ),
            deployable=False,
        )

    if not can_process_port:
        return CompiledPlan(
            node_id=profile.node_id,
            contract_name=contract.name,
            assurance=contract.assurance,
            steps=tuple(steps),
            fidelity=Fidelity.BLOCKED,
            uncovered_requests=tuple(uncovered),
            rationale=f"请求探针不可用且无进程+端口代理可回退，缺口 [{gap}] 无法补偿。",
            deployable=False,
        )

    return CompiledPlan(
        node_id=profile.node_id,
        contract_name=contract.name,
        assurance=contract.assurance,
        steps=tuple(steps),
        fidelity=Fidelity.DEGRADED,
        covered_requests=tuple(covered),
        uncovered_requests=tuple(uncovered),
        rationale=(
            f"节点 {profile.node_id} 为旧代能力，无法执行请求类 [{gap}] 的探针；"
            "编译器显式降级为进程+端口组合代理。该代理无法发现「进程活着、端口在听，"
            "但业务请求已失败」的副本，发布器必须将其计为 proxy_only 而非业务健康，"
            "并采取补偿控制（不纳入严格业务健康配额 / 不承载关键请求流量 / 小批闸门）。"
        ),
        deployable=True,
    )


def compile_fleet(contract: ReadinessContract,
                  profiles: dict[str, NodeProfile] | list[NodeProfile],
                  policy: CompilePolicy | None = None) -> dict[str, CompiledPlan]:
    """编译整队节点，返回 node_id -> plan。"""
    if isinstance(profiles, list):
        profiles = {p.node_id: p for p in profiles}
    return {nid: compile_plan(contract, profile, policy) for nid, profile in profiles.items()}


def overall_fidelity(plans: dict[str, CompiledPlan]) -> Fidelity:
    """整队编译结果的总体判定：任一 BLOCKED 则 BLOCKED；否则任一 DEGRADED 则 DEGRADED。"""
    fidelities = {p.fidelity for p in plans.values()}
    if Fidelity.BLOCKED in fidelities:
        return Fidelity.BLOCKED
    if Fidelity.DEGRADED in fidelities:
        return Fidelity.DEGRADED
    return Fidelity.EQUIVALENT
