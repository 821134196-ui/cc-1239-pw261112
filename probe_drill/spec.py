"""JSON 就绪规格加载器。

规格文件是纯数据（不执行其中任何内容），形如：

.. code-block:: json

    {
      "contract": {"name": "...", "port": 8080,
                   "request_classes": ["business.order"],
                   "critical_request": "business.order"},
      "nodes": [
        {"node_id": "old-1", "generation": "legacy"},
        {"node_id": "new-1", "generation": "modern",
         "supported_requests": ["ping", "business.order"]}
      ],
      "compile_policy": {"allow_degraded_fallback": true,
                         "deny_degraded_for_release": false}
    }

未显式给出 ``supported_kinds`` 时按代际使用默认能力画像。
"""
from __future__ import annotations

import json
from pathlib import Path

from .model import CompilePolicy, Generation, NodeProfile, ProbeKind, ReadinessContract

_DEFAULT_KINDS = {
    Generation.LEGACY: frozenset({ProbeKind.PROCESS, ProbeKind.PORT, ProbeKind.PROCESS_PORT}),
    Generation.MODERN: frozenset(
        {ProbeKind.PROCESS, ProbeKind.PORT, ProbeKind.PROCESS_PORT, ProbeKind.REQUEST}),
}
_DEFAULT_REQUESTS = {
    Generation.LEGACY: frozenset(),
    Generation.MODERN: frozenset({"ping", "business.order"}),
}


def parse_contract(data: dict) -> ReadinessContract:
    return ReadinessContract(
        name=data["name"],
        service_name=data.get("service_name", "order-service"),
        require_process=data.get("require_process", True),
        port=data.get("port", 8080),
        request_classes=tuple(data.get("request_classes", ())),
        freshness_ticks=data.get("freshness_ticks", 4),
        critical_request=data.get("critical_request"),
    )


def parse_profile(data: dict) -> NodeProfile:
    gen = Generation(data.get("generation", Generation.LEGACY.value))
    if data.get("supported_kinds"):
        kinds = frozenset(ProbeKind(k) for k in data["supported_kinds"])
    else:
        kinds = _DEFAULT_KINDS[gen]
    requests = frozenset(data.get("supported_requests", _DEFAULT_REQUESTS[gen]))
    return NodeProfile(
        node_id=data["node_id"],
        generation=gen,
        supported_kinds=kinds,
        supported_requests=requests,
        label=data.get("label", ""),
    )


def parse_policy(data: dict | None) -> CompilePolicy:
    data = data or {}
    return CompilePolicy(
        allow_degraded_fallback=data.get("allow_degraded_fallback", True),
        deny_degraded_for_release=data.get("deny_degraded_for_release", False),
    )


def load_spec(path: str | Path) -> tuple[ReadinessContract, list[NodeProfile], CompilePolicy]:
    """加载规格文件，返回 (契约, 节点画像列表, 编译策略)。"""
    raw = Path(path).read_text(encoding="utf-8")
    data = json.loads(raw)
    contract = parse_contract(data["contract"])
    profiles = [parse_profile(n) for n in data.get("nodes", [])]
    policy = parse_policy(data.get("compile_policy"))
    return contract, profiles, policy
