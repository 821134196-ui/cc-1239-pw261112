"""把演练结果渲染成中文对比报告 / Markdown / JSON。"""
from __future__ import annotations

import json
from collections import Counter
from pathlib import Path
from typing import Any

from .drill import Comparison, DrillReport
from .model import json_dumps

STRATEGY_TITLE = {
    "probe_first": "① 先换探针（新请求探针先行，再迁服务）",
    "service_first": "② 先迁服务（旧进程+端口探针在跑，事后换探针）",
    "strict_refused": "③ 严格策略对照（禁止降级 → 编译期不能发布）",
    "naive_late": "④ 朴素记账对照（缺证/迟到按健康处理）",
}


def gate_counts(report: DrillReport) -> dict[str, int]:
    return dict(Counter(d["verdict"] for d in report.gate_decisions))


def _fmt(v: Any) -> str:
    return "—" if v is None else str(v)


def _char_width(ch: str) -> int:
    import unicodedata
    return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1


def _wrap_cn(text: str, width: int = 76) -> list[str]:
    """按显示宽度折行（中文按 2 宽）；ASCII 单词不拆断，CJK 可逐字断行。"""
    import re
    import unicodedata

    def w(ch: str) -> int:
        return 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1

    # token：ASCII 单词/数字整体、空白串、其余字符（含中文与标点）逐字
    tokens = re.findall(r"[A-Za-z0-9_.\-]+|\s+|.", text, flags=re.S)
    lines: list[str] = []
    cur = ""
    cur_w = 0
    for tok in tokens:
        tok_w = sum(w(c) for c in tok)
        if cur_w + tok_w > width and cur.strip():
            lines.append(cur.rstrip())
            cur = ""
            cur_w = 0
            if tok.isspace():
                continue
        cur += tok
        cur_w += tok_w
    if cur.strip():
        lines.append(cur.rstrip())
    return lines


def _compiler_table(report: DrillReport) -> list[str]:
    lines = ["| 节点 | 代际 | 编译判定 | 覆盖的请求类 | 未覆盖缺口 | 理由 |",
             "| --- | --- | --- | --- | --- | --- |"]
    for nid, plan in report.compiled_plans.items():
        gen = "现代(v2)" if nid.startswith("modern") else "旧代(v1)"
        verdict_cn = {
            "logically_equivalent": "逻辑等价",
            "explicit_degradation": "明确降级",
            "cannot_release": "不能发布",
        }.get(plan["fidelity"], plan["fidelity"])
        covered = ",".join(plan["covered_requests"]) or "—"
        uncovered = ",".join(plan["uncovered_requests"]) or "—"
        reason = plan["rationale"].replace("|", "／")
        if len(reason) > 64:
            reason = reason[:64] + "…"
        lines.append(f"| {nid} | {gen} | {verdict_cn} | {covered} | {uncovered} | {reason} |")
    return lines


def _milestones(report: DrillReport, limit: int = 18) -> list[str]:
    out: list[str] = []
    for e in report.events:
        if e["category"] in ("rollout", "remediation") or (
            e["category"] == "report"
        ) or (e["category"] == "gate" and e.get("verdict") in ("block", "degraded_go", "go")):
            msg = e["message"]
            if len(msg) > 110:
                msg = msg[:110] + "…"
            out.append(f"  t={e['tick']:>2} [{e['category']:<11}] {msg}")
    if len(out) > limit:
        out = out[:limit] + [f"  …（其余 {len(out) - limit} 条见 JSON 事件账本）"]
    return out


def _metric_row(label: str, key: str, cmp: Comparison) -> str:
    reports = (cmp.probe_first, cmp.service_first, cmp.strict_refused, cmp.naive_late)
    vals = [getattr(r, key) for r in reports]
    return "| " + label + " | " + " | ".join(_fmt(v) for v in vals) + " |"


def render_comparison_text(cmp: Comparison) -> str:
    p, s, strict, naive = cmp.probe_first, cmp.service_first, cmp.strict_refused, cmp.naive_late
    L: list[str] = []
    L.append("=" * 78)
    L.append("探针编译器 × 发布演练器 —— 两代节点混跑 / 部分探针迟到 对比报告")
    L.append("=" * 78)
    L.append(f"场景：{cmp.scenario_name}")
    L.append("集群：6 副本 = 3 旧代（仅进程+端口组合探针）+ 3 现代（支持 business.order 请求探针）")
    L.append("故障：v2 全部副本进程存活、端口监听、ping 正常，但 business.order 请求失败")
    L.append("迟到：modern-a 关键失败信号延迟 3 tick；modern-b/c 延迟 2；legacy-a/c 组合探针延迟 2/1")
    L.append("")
    L.append("-" * 78)
    L.append("一、探针编译器按能力编译新业务契约（以「先换探针」路线下发的计划为例）")
    L.append("-" * 78)
    L.extend(_compiler_table(p))
    L.append("")
    L.append(f"整队编译判定分布：{p.compiler_verdicts}")
    L.append("  → 现代节点：请求探针直接覆盖契约 → 逻辑等价；")
    L.append("  → 旧节点：无法跑请求探针，显式降级为进程+端口代理并登记缺口 → 明确降级；")
    L.append("  → 严格策略（③）下旧节点绑定被判 cannot_release，发布在动作前被拒绝。")
    L.append("")
    L.append("-" * 78)
    L.append("二、四条路线的关键指标对比")
    L.append("-" * 78)
    header = ("| 指标 | ①先换探针 | ②先迁服务 | ③严格拒绝 | ④朴素迟到记账 |")
    sep = "| --- | --- | --- | --- | --- |"
    L.append(header)
    L.append(sep)
    rows = [
        ("最终结局", "outcome"),
        ("升级批次数 / 总批次", None),
        ("首次升级 tick", "first_upgrade_tick"),
        ("首次确认业务故障 tick", "first_detect_tick"),
        ("故障检测延迟(tick)", "detection_delay_ticks"),
        ("回滚开始 tick", "rollback_start_tick"),
        ("回滚后恢复 tick", "recovered_tick"),
        ("业务请求总数( offer )", "requests_offered"),
        ("其中路由成功处理", "requests_routed"),
        ("其中路由到坏副本而失败", "requests_failed"),
        ("因健康容量不足丢弃", "requests_dropped"),
        ("★ 业务死副本被计健康(副本-tick)", "misclassified_business_dead_node_ticks"),
    ]
    for label, key in rows:
        if key == "outcome":
            L.append(_metric_row(label, key, cmp))
        elif key is None:
            def batch_fmt(r: DrillReport) -> str:
                return f"{r.batches_upgraded}/{r.batches_total}（过闸 {r.batches_gated}）"
            L.append("| " + label + " | " + " | ".join(
                batch_fmt(r) for r in (p, s, strict, naive)) + " |")
        else:
            L.append(_metric_row(label, key, cmp))
    L.append("")
    L.append("闸门判定计数（go/hold/degraded_go/block）：")
    for title, r in zip(STRATEGY_TITLE.values(), (p, s, strict, naive)):
        L.append(f"  {title}: {gate_counts(r)}")
    L.append("")
    L.append("-" * 78)
    L.append("三、核心结论")
    L.append("-" * 78)
    L.extend(_wrap_cn(
        f"1. 先换探针：新请求探针在迁移前就位。B0 升级后 modern-a 的失败信号虽迟到 3 tick，"
        f"但 epoch 栅栏 + UNKNOWN 保守核算使其在证据到达前不计健康、不放流量；"
        f"t={p.first_detect_tick} 失败到达即触发闸门 BLOCK 并回滚。"
        f"「业务死副本被误计健康」= {p.misclassified_business_dead_node_ticks} 副本-tick，"
        f"业务请求失败 = {p.requests_failed}。"
    ))
    L.extend(_wrap_cn(
        f"2. 先迁服务：迁移窗口内只有进程+端口探针，6 个 v2 坏副本全部被旧口径计为健康，"
        f"3 批全部放行；直到 t={s.swap_tick} 换探针后"
        f"才于 t={s.first_detect_tick} 确认业务故障（检测延迟 {s.detection_delay_ticks} tick）。"
        f"误计健康 {s.misclassified_business_dead_node_ticks} 副本-tick，"
        f"业务请求失败 {s.requests_failed}，另有容量不足丢弃 {s.requests_dropped}。"
    ))
    L.extend(_wrap_cn(
        f"3. 严格策略③在编译期即对旧节点绑定给出 cannot_release"
        f"（判定分布 {strict.compiler_verdicts}），零变更、零暴露；"
        f"说明三态区分让发布器能在「等价可发布 / 降级带补偿 / 拒绝发布」之间显式决策。"
    ))
    L.extend(_wrap_cn(
        f"4. 朴素记账④把迟到/缺失证据当健康且不做 epoch 栅栏，"
        f"即使装了新探针也会在失败信号到达前把坏副本计入健康："
        f"误计 {naive.misclassified_business_dead_node_ticks} 副本-tick、"
        f"失败请求 {naive.requests_failed}——反证本演练器核算口径的必要性。"
    ))
    L.append("")
    L.append("-" * 78)
    L.append("四、关键时间线：先换探针")
    L.append("-" * 78)
    L.extend(_milestones(p))
    L.append("")
    L.append("-" * 78)
    L.append("五、关键时间线：先迁服务")
    L.append("-" * 78)
    L.extend(_milestones(s))
    L.append("")
    L.append("=" * 78)
    L.append("判定口径：misclassified = 地面真值 business.order 已失败、但发布器健康集合"
             "（闸门配额/路由）仍包含该副本的 tick 数。")
    L.append("=" * 78)
    return "\n".join(L)


def render_comparison_markdown(cmp: Comparison) -> str:
    """Markdown 版（写入 results/comparison.md）。"""
    text = render_comparison_text(cmp)
    # 文本报告本身已是等宽表格；包一层代码块保证终端对齐。
    return "# 探针编译器与发布演练器 —— 对比报告\n\n```text\n" + text + "\n```\n"


def comparison_to_dict(cmp: Comparison) -> dict[str, Any]:
    return {
        "scenario_name": cmp.scenario_name,
        "reports": {
            "probe_first": cmp.probe_first.to_dict(),
            "service_first": cmp.service_first.to_dict(),
            "strict_refused": cmp.strict_refused.to_dict(),
            "naive_late": cmp.naive_late.to_dict(),
        },
    }


def write_artifacts(cmp: Comparison, outdir: str | Path = "results") -> dict[str, Path]:
    out = Path(outdir)
    out.mkdir(parents=True, exist_ok=True)
    json_path = out / "drill_report.json"
    md_path = out / "comparison.md"
    txt_path = out / "comparison.txt"
    json_path.write_text(json_dumps(comparison_to_dict(cmp)) + "\n", encoding="utf-8")
    md_path.write_text(render_comparison_markdown(cmp), encoding="utf-8")
    txt_path.write_text(render_comparison_text(cmp) + "\n", encoding="utf-8")
    return {"json": json_path, "markdown": md_path, "text": txt_path}
