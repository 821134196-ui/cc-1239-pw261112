"""命令行入口。

用法
----
    python -m probe_drill compare                 # 运行完整对比演练并打印中文报告
    python -m probe_drill compare --out results  # 同时落盘 JSON / Markdown / TXT
    python -m probe_drill run --strategy probe-first
    python -m probe_drill run --strategy service-first --json
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .drill import run_comparison, run_drill
from .model import json_dumps
from .publisher import PublisherPolicy
from .compiler import CompilePolicy, compile_fleet, overall_fidelity
from .model import Fidelity, Strategy
from .report import render_comparison_text, write_artifacts
from .spec import load_spec


_VERDICT_CN = {
    "logically_equivalent": "逻辑等价",
    "explicit_degradation": "明确降级",
    "cannot_release": "不能发布",
}


def _cmd_compile(args: argparse.Namespace) -> int:
    contract, profiles, policy = load_spec(args.spec)
    plans = compile_fleet(contract, profiles, policy)
    overall = overall_fidelity(plans)
    if args.json:
        print(json_dumps({
            "spec": str(args.spec),
            "contract": contract.to_dict(),
            "overall_fidelity": overall.value,
            "policy": policy.to_dict(),
            "plans": {nid: p.to_dict() for nid, p in plans.items()},
        }))
        return 0
    print(f"规格：{args.spec}")
    print(f"契约：{contract.name}（assurance={contract.assurance}，"
          f"request_classes={contract.request_classes or '（无）'}）")
    print("-" * 78)
    profile_by_id = {p.node_id: p for p in profiles}
    for nid, plan in plans.items():
        gen = profile_by_id[nid].generation.value
        cn = _VERDICT_CN[plan.fidelity.value]
        print(f"[{nid}] generation={gen}  判定={cn}（{plan.fidelity.value}）"
              f"  deployable={plan.deployable}")
        for step in plan.steps:
            print(f"    - {step.key:<28} kind={step.kind.value:<12} target={step.target}")
        if plan.uncovered_requests:
            print(f"    ! 未覆盖请求类（缺口）：{', '.join(plan.uncovered_requests)}")
        print(f"    理由：{plan.rationale}")
    print("-" * 78)
    print(f"整队判定：{_VERDICT_CN[overall.value]}（{overall.value}）")
    # 存在不可发布绑定 → 退出码 3，便于脚本 / CI 判定
    return 0 if all(p.deployable for p in plans.values()) else 3


def _cmd_compare(args: argparse.Namespace) -> int:
    cmp = run_comparison()
    text = render_comparison_text(cmp)
    print(text)
    if not args.no_write:
        paths = write_artifacts(cmp, args.out)
        print("\n[已写出演练产物]")
        for kind, path in paths.items():
            print(f"  {kind:<8} {path.resolve()}")
    return 0


def _cmd_run(args: argparse.Namespace) -> int:
    strategy_map = {
        "probe-first": Strategy.PROBE_FIRST,
        "service-first": Strategy.SERVICE_FIRST,
    }
    if args.strategy in ("strict", "naive"):
        if args.strategy == "strict":
            report = run_drill(
                Strategy.PROBE_FIRST,
                compile_policy=CompilePolicy(deny_degraded_for_release=True),
            )
        else:
            report = run_drill(
                Strategy.PROBE_FIRST,
                publisher_policy=PublisherPolicy(
                    unknown_as_healthy=True,
                    epoch_fencing=False,
                    strict_business_count=False,
                ),
            )
    else:
        report = run_drill(strategy_map[args.strategy])
    if args.json:
        print(json_dumps(report.to_dict()))
    else:
        print(f"场景：{report.scenario}")
        print(f"路线：{report.strategy}    结局：{report.outcome}")
        print(f"首次升级 t={report.first_upgrade_tick}  首次确认故障 t={report.first_detect_tick} "
              f"（延迟 {report.detection_delay_ticks} tick）")
        print(f"回滚开始 t={report.rollback_start_tick}  恢复 t={report.recovered_tick}")
        print(f"请求：offer={report.requests_offered} routed={report.requests_routed} "
              f"failed={report.requests_failed} dropped={report.requests_dropped}")
        print(f"★ 业务死副本被计健康：{report.misclassified_business_dead_node_ticks} 副本-tick")
        print(f"编译判定分布：{report.compiler_verdicts}")
        from collections import Counter
        print(f"闸门判定计数：{dict(Counter(d['verdict'] for d in report.gate_decisions))}")
        print("\n关键事件：")
        for e in report.events:
            if e["category"] in ("rollout", "report", "remediation"):
                print(f"  t={e['tick']:>2} [{e['category']:<11}] {e['message']}")
    if args.out:
        out = Path(args.out)
        out.mkdir(parents=True, exist_ok=True)
        (out / f"run_{report.strategy}.json").write_text(
            json_dumps(report.to_dict()) + "\n", encoding="utf-8")
        print(f"\n[JSON 已写出] {(out / f'run_{report.strategy}.json').resolve()}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="probe_drill",
        description="探针编译器与发布演练器：两代节点混跑、探针迟到、先换探针 vs 先迁服务对比",
    )
    sub = parser.add_subparsers(dest="command")

    p_cmp = sub.add_parser("compare", help="运行四条路线的完整对比并输出中文报告")
    p_cmp.add_argument("--out", default="results", help="产物目录（默认 results）")
    p_cmp.add_argument("--no-write", action="store_true", help="只打印，不写文件")
    p_cmp.set_defaults(func=_cmd_compare)

    p_run = sub.add_parser("run", help="运行单条路线")
    p_run.add_argument("--strategy", required=True,
                        choices=["probe-first", "service-first", "strict", "naive"])
    p_run.add_argument("--json", action="store_true", help="输出完整 JSON")
    p_run.add_argument("--out", default=None, help="JSON 产物目录")
    p_run.set_defaults(func=_cmd_run)

    p_compile = sub.add_parser("compile", help="把 JSON 就绪规格编译为各节点探针计划")
    p_compile.add_argument("--spec", required=True, help="规格 JSON 路径，如 specs/readiness-business.json")
    p_compile.add_argument("--json", action="store_true", help="输出完整 JSON")
    p_compile.set_defaults(func=_cmd_compile)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    if argv is None:
        argv = sys.argv[1:]
    if not argv:
        argv = ["compare"]  # 无参数默认跑完整对比
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
