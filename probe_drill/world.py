"""被测服务的地面真值世界。

关键建模：一个副本可以同时满足
``process_alive=True`` 且 ``port_open=True``，却在某类业务请求上失败
（例如新版本缺少依赖配置：进程没崩、端口在听，但 ``business.order`` 处理报错）。
旧探针只能看到前两个信号，新请求探针才能看到第三个。
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .model import CompiledStep, NodeProfile, ProbeKind


@dataclass
class ReplicaState:
    node_id: str
    profile: NodeProfile
    version: str = "v1"
    epoch: int = 0
    process_alive: bool = True
    port_open: bool = True
    # request_class -> 地面真值：该副本当前能否正确处理此类请求
    request_capability: dict[str, bool] = field(
        default_factory=lambda: {"ping": True, "business.order": True}
    )
    upgraded_at_tick: int | None = None

    def is_business_dead(self, critical_request: str) -> bool:
        """已失去关键业务能力（进程/端口可能仍然正常）。"""
        return not self.request_capability.get(critical_request, False)


class World:
    """两代节点混跑的集群地面真值。"""

    def __init__(self, profiles: list[NodeProfile],
                 request_classes: tuple[str, ...] = ("ping", "business.order")):
        self.replicas: dict[str, ReplicaState] = {}
        for p in profiles:
            self.replicas[p.node_id] = ReplicaState(
                node_id=p.node_id,
                profile=p,
                request_capability={rc: True for rc in request_classes},
            )

    def __getitem__(self, node_id: str) -> ReplicaState:
        return self.replicas[node_id]

    def ids(self) -> list[str]:
        return list(self.replicas.keys())

    def bump_epoch(self, node_id: str, tick: int) -> int:
        """版本纪元 +1（升级 / 回滚都会调用），返回新 epoch。"""
        r = self.replicas[node_id]
        r.epoch += 1
        r.upgraded_at_tick = tick
        return r.epoch

    def upgrade(self, node_id: str, version: str, tick: int,
                breaks_requests: tuple[str, ...] = ("business.order",),
                keep_process_port: bool = True) -> int:
        """把副本切到新版本并注入版本故障。

        演练脚本中 v2 的典型故障：进程与端口照常（旧探针无法发现），
        但指定请求类失去处理能力（新请求探针可以发现）。
        """
        r = self.replicas[node_id]
        r.version = version
        r.process_alive = True
        r.port_open = True if keep_process_port else False
        for rc in r.request_capability:
            r.request_capability[rc] = rc not in breaks_requests
        return self.bump_epoch(node_id, tick)

    def rollback(self, node_id: str, tick: int) -> int:
        """回滚到已知良好的 v1，恢复全部请求能力。"""
        r = self.replicas[node_id]
        r.version = "v1"
        r.process_alive = True
        r.port_open = True
        for rc in r.request_capability:
            r.request_capability[rc] = True
        return self.bump_epoch(node_id, tick)

    # -- 探针执行：把编译步骤作用到地面真值，产出 ok / detail -------------
    def evaluate_step(self, node_id: str, step: CompiledStep) -> tuple[bool, str]:
        r = self.replicas[node_id]
        if step.kind is ProbeKind.PROCESS:
            return r.process_alive, f"process alive={r.process_alive} pid=sim-{node_id}"
        if step.kind is ProbeKind.PORT:
            return r.port_open, f"tcp listen on :8080 = {r.port_open}"
        if step.kind is ProbeKind.PROCESS_PORT:
            ok = r.process_alive and r.port_open
            return ok, (f"process_alive={r.process_alive} port_open={r.port_open} "
                        f"-> {'ready' if ok else 'not-ready'}")
        if step.kind is ProbeKind.REQUEST:
            rc = step.request_class or ""
            ok = r.request_capability.get(rc, False)
            if ok:
                return True, f"request {rc!r} accepted and handled (200 ok)"
            return False, (f"request {rc!r} failed: service accepts TCP but business "
                           f"handler returns 500 / dependency unavailable")
        raise ValueError(f"unknown probe kind: {step.kind}")

    def business_dead_nodes(self, critical_request: str) -> list[str]:
        return [nid for nid, r in self.replicas.items()
                if r.is_business_dead(critical_request)]
