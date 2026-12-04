"""核心领域模型：枚举与不可变数据结构。

本模块只描述「是什么」，不含编译 / 仿真逻辑。
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field, asdict
from enum import Enum
from typing import Any, Iterable


# ---------------------------------------------------------------------------
# 枚举
# ---------------------------------------------------------------------------

class ProbeKind(str, Enum):
    """探针种类，保真度从低到高。"""

    PROCESS = "process"            # 进程是否存活（旧节点可用）
    PORT = "port"                  # 端口是否监听（旧节点可用）
    PROCESS_PORT = "process_port"  # 进程 + 端口组合（旧节点表达就绪的方式）
    REQUEST = "request"            # 真实请求探针：服务能否接到并正确处理某类请求（新节点）


class Generation(str, Enum):
    """节点代际 / 探针运行时能力。"""

    LEGACY = "legacy"   # 第一代节点：探针代理只能跑进程 / 端口组合
    MODERN = "modern"   # 第二代节点：额外支持请求级探针


class Fidelity(str, Enum):
    """编译器 / 发布器对「编译后探针相对就绪契约」的三态判定。"""

    EQUIVALENT = "logically_equivalent"   # 逻辑等价：契约的每一条要求都被忠实探针覆盖
    DEGRADED = "explicit_degradation"     # 明确降级：只能用更弱的代理信号，缺口被显式登记
    BLOCKED = "cannot_release"            # 不能发布：无可用的可接受探针，或策略禁止降级


class HealthVerdict(str, Enum):
    """发布器看到的三值健康（探针证据层面）。"""

    HEALTHY = "healthy"    # 所有在跑步骤都有新鲜的通过证据
    UNHEALTHY = "unhealthy"  # 有新鲜的失败证据（含业务请求失败）
    UNKNOWN = "unknown"    # 证据缺失 / 迟到 / 过期 / 跨 epoch，不能当作健康


class Certification(str, Enum):
    """健康结论的「认证级别」——决定它能否计入严格业务健康数量。"""

    BUSINESS = "business_confirmed"   # 由请求级探针直接证明业务能力（逻辑等价计划）
    PROXY = "proxy_only"              # 仅有进程+端口代理通过（明确降级计划）
    PROCESS_PORT = "process_port"     # 当前生效契约本身就是进程+端口（旧探针时代）
    NONE = "none"


class GateVerdict(str, Enum):
    """滚动发布单批闸门的判定。"""

    GO = "go"                  # 证据充分且全部满足，可推进下一批
    HOLD = "hold"              # 证据尚未到齐（探针迟到），继续等待
    DEGRADED_GO = "degraded_go"  # 仅降级代理通过，按补偿策略带条件推进
    BLOCK = "block"            # 出现确认失败 / 等待超时，不能推进


class DrillOutcome(str, Enum):
    """一次演练的最终结局。"""

    COMPLETED = "completed"          # 全部批次按闸门推进完成
    BLOCKED_ROLLED_BACK = "blocked_rolled_back"  # 触发不能发布判定，回滚恢复
    REFUSED = "refused"              # 编译 / 规划期即判定不能发布，动作未发生


class Strategy(str, Enum):
    """两种变更排序。"""

    PROBE_FIRST = "probe_first"    # 先换探针（编译并下发新探针计划），再迁服务
    SERVICE_FIRST = "service_first"  # 先迁服务（旧进程+端口探针在跑），再换探针


# ---------------------------------------------------------------------------
# 契约 / 能力 / 编译产物
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ReadinessContract:
    """逻辑就绪契约：发布侧希望「副本就绪」到底意味着什么。

    ``request_classes`` 为空表示经典契约——就绪仅由进程 + 端口表达；
    非空表示业务契约——还要求服务能正确处理给定类别的请求。
    """

    name: str
    service_name: str = "order-service"
    require_process: bool = True
    port: int | None = 8080
    request_classes: tuple[str, ...] = ()
    freshness_ticks: int = 4
    critical_request: str | None = None  # 演练流量压测的关键请求类

    @property
    def assurance(self) -> str:
        return "business" if self.request_classes else "process_port"

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["request_classes"] = list(self.request_classes)
        d["assurance"] = self.assurance
        return d


@dataclass(frozen=True)
class NodeProfile:
    """节点能力画像：节点按此选择探针。"""

    node_id: str
    generation: Generation
    supported_kinds: frozenset[ProbeKind]
    supported_requests: frozenset[str] = field(default_factory=frozenset)
    label: str = ""

    @staticmethod
    def legacy(node_id: str, label: str = "") -> "NodeProfile":
        return NodeProfile(
            node_id=node_id,
            generation=Generation.LEGACY,
            supported_kinds=frozenset({ProbeKind.PROCESS, ProbeKind.PORT, ProbeKind.PROCESS_PORT}),
            supported_requests=frozenset(),
            label=label or f"第一代节点 {node_id}",
        )

    @staticmethod
    def modern(node_id: str, supported_requests: Iterable[str] = ("ping", "business.order"),
               label: str = "") -> "NodeProfile":
        return NodeProfile(
            node_id=node_id,
            generation=Generation.MODERN,
            supported_kinds=frozenset(
                {ProbeKind.PROCESS, ProbeKind.PORT, ProbeKind.PROCESS_PORT, ProbeKind.REQUEST}),
            supported_requests=frozenset(supported_requests),
            label=label or f"第二代节点 {node_id}",
        )


@dataclass(frozen=True)
class CompiledStep:
    """编译后的单个可执行探针步骤。"""

    key: str                       # 观测 / 去重键，如 ``process_port`` / ``request:business.order``
    kind: ProbeKind
    target: str                    # 人类可读目标
    request_class: str | None = None
    faithful: bool = True          # 是否直接覆盖契约要求（False=代理性旁路）
    expectation: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["kind"] = self.kind.value
        return d


@dataclass(frozen=True)
class CompiledPlan:
    """编译器为某个节点产出的探针计划 + 三态判定。"""

    node_id: str
    contract_name: str
    assurance: str
    steps: tuple[CompiledStep, ...]
    fidelity: Fidelity
    covered_requests: tuple[str, ...] = ()
    uncovered_requests: tuple[str, ...] = ()
    rationale: str = ""
    deployable: bool = True

    @property
    def step_keys(self) -> tuple[str, ...]:
        return tuple(s.key for s in self.steps)

    def request_step(self, request_class: str) -> CompiledStep | None:
        for s in self.steps:
            if s.kind is ProbeKind.REQUEST and s.request_class == request_class:
                return s
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "contract_name": self.contract_name,
            "assurance": self.assurance,
            "fidelity": self.fidelity.value,
            "covered_requests": list(self.covered_requests),
            "uncovered_requests": list(self.uncovered_requests),
            "rationale": self.rationale,
            "deployable": self.deployable,
            "steps": [s.to_dict() for s in self.steps],
        }


@dataclass(frozen=True)
class CompilePolicy:
    """编译 / 发布策略。"""

    allow_degraded_fallback: bool = True  # 能力不足时允许回退到进程+端口代理（显式降级）
    deny_degraded_for_release: bool = False  # 严格业务保障：存在降级绑定即判定不能发布

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# ---------------------------------------------------------------------------
# 观测与事件
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Observation:
    """一次探针观测。

    ``exec_tick`` 是探针真实执行的时钟；``arrive_tick`` 是结果送达发布器的时钟
    （>= exec_tick，差值即迟到延迟）；``epoch`` 是执行时副本的版本纪元，
    升级会 bump epoch，旧 epoch 的迟到证据不得用于认证新版本。
    """

    obs_id: str
    node_id: str
    step_key: str
    exec_tick: int
    arrive_tick: int
    epoch: int
    ok: bool
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class Event:
    """演练事件账本条目。"""

    tick: int
    category: str          # compile / probe / publish / gate / rollout / traffic / remediation / report
    message: str
    node_id: str | None = None
    verdict: str | None = None
    data: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def json_dumps(obj: Any) -> str:
    """统一的 JSON 序列化（枚举 / dataclass 友好）。"""
    return json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=False)
