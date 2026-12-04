"""内置演练场景：两代节点混跑 + 部分探针迟到 + v2 业务故障。

场景脚本（确定性，无随机）
--------------------------
* 6 个副本，每个滚动批次两代混编：
  B0 = [modern-a, legacy-a]，B1 = [modern-b, legacy-b]，B2 = [modern-c, legacy-c]。
* 新业务就绪契约要求请求类 ``business.order``；旧契约只有进程+端口组合。
* 目标版本 v2 注入典型故障：进程存活、端口监听、``ping`` 正常，
  唯独 ``business.order`` 处理失败——旧探针全部报健康，新请求探针能抓到。
* 部分探针迟到（``late_delays``，单位 tick），其中 modern-a 的关键失败信号迟到 3 tick，
  另有旧节点组合探针迟到，用来验证 epoch 栅栏与 UNKNOWN 保守核算。
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .model import NodeProfile, ReadinessContract


OLD_CONTRACT = ReadinessContract(
    name="order-service-readiness-v1-process-port",
    service_name="order-service",
    port=8080,
    request_classes=(),
    freshness_ticks=4,
    critical_request=None,
)

NEW_CONTRACT = ReadinessContract(
    name="order-service-readiness-v2-business-request",
    service_name="order-service",
    port=8080,
    request_classes=("business.order",),
    freshness_ticks=4,
    critical_request="business.order",
)

# 每 tick 每个副本容量（可成功/承载的关键请求数）与集群总请求负载。
LOAD_PER_TICK = 6
CAPACITY_PER_REPLICA = 3
HORIZON_TICKS = 26
SWAP_SETTLE_TICKS = 4          # 先换探针路线：下发后等待观测收敛的 tick 数
SERVICE_FIRST_START_TICK = 1   # 先迁服务路线：首个批次升级时刻
POST_MIGRATION_SWAP_DELAY = 2  # 迁完最后一批后，过多少 tick 换探针
ROLLBACK_SETTLE_TICKS = 6


@dataclass(frozen=True)
class Scenario:
    name: str
    profiles: list[NodeProfile]
    old_contract: ReadinessContract
    new_contract: ReadinessContract
    batches: tuple[tuple[str, ...], ...]
    late_delays: dict[tuple[str, str], int]
    load_per_tick: int = LOAD_PER_TICK
    capacity_per_replica: int = CAPACITY_PER_REPLICA
    horizon_ticks: int = HORIZON_TICKS
    swap_settle_ticks: int = SWAP_SETTLE_TICKS
    service_first_start_tick: int = SERVICE_FIRST_START_TICK
    post_migration_swap_delay: int = POST_MIGRATION_SWAP_DELAY
    rollback_settle_ticks: int = ROLLBACK_SETTLE_TICKS
    target_version: str = "v2"
    broken_requests: tuple[str, ...] = ("business.order",)

    def node_ids(self) -> list[str]:
        return [p.node_id for p in self.profiles]


def mixed_generation_late_scenario() -> Scenario:
    profiles = [
        NodeProfile.modern("modern-a", label="第二代节点 modern-a（请求探针）"),
        NodeProfile.legacy("legacy-a", label="第一代节点 legacy-a（进程+端口）"),
        NodeProfile.modern("modern-b", label="第二代节点 modern-b（请求探针）"),
        NodeProfile.legacy("legacy-b", label="第一代节点 legacy-b（进程+端口）"),
        NodeProfile.modern("modern-c", label="第二代节点 modern-c（请求探针）"),
        NodeProfile.legacy("legacy-c", label="第一代节点 legacy-c（进程+端口）"),
    ]
    batches = (
        ("modern-a", "legacy-a"),
        ("modern-b", "legacy-b"),
        ("modern-c", "legacy-c"),
    )
    late_delays = {
        # 关键失败信号迟到：modern-a 的业务请求失败结果晚 3 tick 才到发布器
        ("modern-a", "request:business.order"): 3,
        ("modern-b", "request:business.order"): 2,
        ("modern-c", "request:business.order"): 2,
        # 旧节点的进程+端口组合探针也有迟到（跨两种探针时代都会经过该 step_key）
        ("legacy-a", "process_port"): 2,
        ("legacy-c", "process_port"): 1,
    }
    return Scenario(
        name="两代混跑-部分探针迟到-v2业务故障",
        profiles=profiles,
        old_contract=OLD_CONTRACT,
        new_contract=NEW_CONTRACT,
        batches=batches,
        late_delays=late_delays,
    )


def make_scenario(**overrides) -> Scenario:
    """以 canonical 场景为底覆盖参数（测试用，例如调整迟到延迟）。"""
    base = mixed_generation_late_scenario()
    fields = {f.name: getattr(base, f.name) for f in base.__dataclass_fields__.values()}
    fields.update(overrides)
    return Scenario(**fields)
