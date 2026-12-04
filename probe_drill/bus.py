"""探针观测总线。

探针代理在某个时钟 tick 执行检查，但结果通过异步通道回传：
``arrive_tick = exec_tick + delay``。``delay`` 按 ``(node_id, step_key)`` 脚本化，
用于复现「部分探针迟到」。总线还保留全部历史观测，发布器只消费已到点的观测。
"""
from __future__ import annotations

from itertools import count

from .model import Observation


class ObservationBus:
    def __init__(self, delays: dict[tuple[str, str], int] | None = None):
        # (node_id, step_key) -> 额外迟到 tick 数
        self.delays: dict[tuple[str, str], int] = dict(delays or {})
        self._id = count(1)
        self._pending: list[Observation] = []
        self.delivered: list[Observation] = []

    def delay_for(self, node_id: str, step_key: str) -> int:
        return max(0, int(self.delays.get((node_id, step_key), 0)))

    def emit(self, node_id: str, step_key: str, exec_tick: int, epoch: int,
             ok: bool, detail: str = "") -> Observation:
        delay = self.delay_for(node_id, step_key)
        obs = Observation(
            obs_id=f"obs-{next(self._id):05d}",
            node_id=node_id,
            step_key=step_key,
            exec_tick=exec_tick,
            arrive_tick=exec_tick + delay,
            epoch=epoch,
            ok=ok,
            detail=detail,
        )
        self._pending.append(obs)
        return obs

    def drain(self, tick: int) -> list[Observation]:
        """交付所有 ``arrive_tick <= tick`` 的观测，按到达/执行顺序返回。"""
        due = [o for o in self._pending if o.arrive_tick <= tick]
        due.sort(key=lambda o: (o.arrive_tick, o.exec_tick, o.obs_id))
        due_ids = {id(o) for o in due}
        self._pending = [o for o in self._pending if id(o) not in due_ids]
        self.delivered.extend(due)
        return due

    def pending_count(self) -> int:
        return len(self._pending)

    def pending_for(self, node_id: str) -> list[Observation]:
        return [o for o in self._pending if o.node_id == node_id]

    def all_observations(self) -> list[Observation]:
        return list(self.delivered) + list(self._pending)
