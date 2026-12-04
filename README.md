# 探针编译器与发布演练器（Probe Compiler & Release Driller）

一个纯 Python 标准库实现的**探针编译器 + 滚动发布演练器**，用来回答一个具体的发布安全问题：

> 两代节点混跑时，旧节点只能用「进程存活 + 端口监听」组合表达就绪，新节点还能发真实请求、
> 检测服务能否接到某一类业务请求。滚动发布期间，如何避免把「进程没崩、端口在听、但业务已经
> 接不住请求」的副本算进健康数量？先换探针和先迁服务，影响差多少？

运行环境：Python ≥ 3.10（开发与验证使用 3.11），**无第三方依赖**。

---

## 1. 题目要求 → 实现落点

| 题目要求 | 实现位置 | 验证 |
| --- | --- | --- |
| 节点按能力选择不同探针；旧节点用进程+端口组合表达就绪；新节点还能检测某类请求 | `probe_drill/model.py`（`ProbeKind`/`NodeProfile`/`Generation`）、`probe_drill/compiler.py` | `tests/test_compiler.py` |
| 探针编译器把逻辑就绪契约 lowered 成逐节点可执行计划 | `compiler.compile_plan / compile_fleet`，规格入口 `probe_drill/spec.py` + `specs/*.json` + `python -m probe_drill compile` | `tests/test_spec.py` |
| 发布器区分**逻辑等价 / 明确降级 / 不能发布** | `model.Fidelity` 三态；编译器对每个绑定出判定；发布闸门 `GateVerdict`（go/hold/degraded_go/block）与 `HealthPublisher.assess_release` | `tests/test_compiler.py`、`tests/test_drill.py::test_strict_policy_refuses_before_any_change` |
| 避免滚动期间把已失去业务能力的副本算进健康数量 | `publisher.py`：三值健康 + 认证级别（`BUSINESS_CONFIRMED` / `PROXY_ONLY` / `PROCESS_PORT`）+ epoch 栅栏 + 保守 UNKNOWN 核算；核心指标 `misclassified_business_dead_node_ticks` | `tests/test_publisher.py`、`tests/test_drill.py` |
| 两代节点混跑验证 | 内置场景 6 副本：`modern-a/b/c`（v2 能力）+ `legacy-a/b/c`（v1 能力），每批两代混编 | `scenarios.py::mixed_generation_late_scenario` |
| 部分探针迟到验证 | `bus.ObservationBus` 按 `(node, step)` 脚本化延迟；关键失败信号迟到 3 tick；另有 0..8 tick 延迟扫描性质测试 | `tests/test_publisher.py`、`test_late_delay_sweep_preserves_safety_invariant` |
| 比较先换探针 vs 先迁服务的影响 | `drill.run_comparison()` 四条路线同脚本对照，`report.py` 出中文对比报告 | `python -m probe_drill compare`、`results/comparison.md` |

---

## 2. 快速开始

```bash
# 1) 跑全部 33 个单元 / 端到端测试
python3 -m unittest discover -s tests -t . -v

# 2) 运行完整对比演练（四条路线），打印中文报告并写出 results/ 产物
python3 -m probe_drill compare
#   或：python3 run_drill.py compare

# 3) 只跑单条路线
python3 -m probe_drill run --strategy probe-first
python3 -m probe_drill run --strategy service-first            # 人类可读摘要
python3 -m probe_drill run --strategy service-first --json      # 完整 JSON

# 4) 用 JSON 规格编译探针计划（退出码 3 表示存在 cannot_release 绑定）
python3 -m probe_drill compile --spec specs/readiness-business.json
python3 -m probe_drill compile --spec specs/readiness-strict.json
```

产物（已随仓库生成，可随时重跑覆盖）：

- `results/comparison.txt` / `results/comparison.md`：中文对比报告
- `results/drill_report.json`：四条路线的完整指标、逐 tick 序列、闸门决策与事件账本

---

## 3. 核心概念与判定语义

### 3.1 探针保真度阶梯

| 探针 | 能证明什么 | 谁能跑 |
| --- | --- | --- |
| `process` | 服务进程存活 | 两代 |
| `port` | TCP 端口在监听 | 两代 |
| `process_port`（组合，AND） | 旧节点表达「就绪」的方式：进程活 **且** 端口听 | 两代（旧节点的唯一就绪表达） |
| `request:<class>` | 服务能**正确处理某类请求**（如 `business.order`） | 仅现代节点，且需声明支持该请求类 |

关键事实：**进程+端口通过 ≠ 业务能力完好**。演练故障脚本让 v2 副本进程不崩、端口照听、
`ping` 正常，唯独 `business.order` 处理失败——这正是旧探针的盲区。

### 3.2 编译器三态判定（`Fidelity`）

编译器输入一个逻辑 `ReadinessContract`（要不要进程/端口、要求哪些请求类）和节点 `NodeProfile`，
输出 `CompiledPlan`（有序探针步骤 + 判定 + 理由 + 缺口）：

- **`logically_equivalent` 逻辑等价**：契约的每条要求都有节点可直接执行、语义对应的探针覆盖。
  例：现代节点编译业务契约 → `process_port` + `request:business.order`，与契约一一对应；
  旧契约（无请求类）在两代节点上编译 `process_port` 也都是等价。
- **`explicit_degradation` 明确降级**：契约要求请求级探测，但旧节点跑不了；编译器**显式**
  回退到 `process_port` 代理，并把未覆盖请求类登记进 `uncovered_requests` 与 rationale。
  降级不被伪装成等价——发布器据此把副本标为 `proxy_only`，严格业务闸门下**不计入业务健康数、
  不承接关键请求流量**，并留下补偿控制记录。
- **`cannot_release` 不能发布**：策略 `deny_degraded_for_release=true`（严格业务保障窗口）
  时，旧节点绑定无合格探针 → 计划 `deployable=false`，发布在**动作发生前**被拒绝；
  或节点连进程+端口都无法表达。

### 3.3 发布器的三值健康与保守核算

每个副本的健康不是二元的：

- `HEALTHY`：计划中所有步骤都有**新鲜**（`exec_tick` 年龄 ≤ `freshness_ticks`）通过证据；
- `UNHEALTHY`：有新鲜失败证据；若失败步骤是 `request:*` 则 `business_dead=True`；
- `UNKNOWN`：观测尚未到达（探针迟到）、过期、或被 epoch 栅栏丢弃——**一律不计健康、不放流量**。

健康结论还带认证级别：`business_confirmed`（等价请求探针）/ `proxy_only`（降级代理）/
`process_port`（当前生效契约本身就是旧的进程+端口）。

两道防误算机制：

1. **epoch 栅栏**：升级/回滚会 bump 副本 epoch；旧 epoch 的探针证据（包括迟到的旧成功结果）
   到达时被丢弃并记账，不能认证新版本。升级动作后副本立即进入「待认证」状态。
2. **口径统一**：滚动闸门配额与流量路由使用同一个 `counted_healthy()` 口径；
   核心安全指标 `misclassified_business_dead_node_ticks` 统计
   「地面真值 `business.order` 已失败、但发布器健康集合仍包含该副本」的副本-tick 数。

滚动闸门 `gate(batch, batch_start, tick)`：有确认失败 → `BLOCK`；证据未齐 → `HOLD` 等待
（超过 `gate_timeout_ticks` 仍未知 → `BLOCK`）；仅降级代理通过 → `DEGRADED_GO`（按策略
带补偿过闸）；全部充分通过 → `GO`。运行期评估若发现确认业务死副本或证据不足，发布器给出
`CANNOT_RELEASE`，演练器随即调度回滚并等待探针确认恢复。

---

## 4. 演练场景（确定性脚本，无随机）

- 6 副本、3 个滚动批次，每批两代混编：
  `B0=[modern-a, legacy-a]`、`B1=[modern-b, legacy-b]`、`B2=[modern-c, legacy-c]`。
- 两条路线使用**完全相同**的世界、故障、迟到表、流量与容量，只改变两个变更的顺序：
  - **① 先换探针**：t=0 按能力下发 v2 业务契约编译计划（现代等价 / 旧代降级），
    收敛 4 tick 后 t=4 开始迁 B0；
  - **② 先迁服务**：t=0 维持旧 `process_port` 契约，t=1 起逐批迁移，
    全部完成后 t=8 才换 v2 探针。
- 故障：v2 全部副本 `business.order` 失败，进程/端口/`ping` 保持正常。
- 迟到表（`arrive = exec + delay`）：

  | 观测键 | 延迟 |
  | --- | --- |
  | `modern-a / request:business.order`（关键失败信号） | 3 tick |
  | `modern-b`、`modern-c / request:business.order` | 2 tick |
  | `legacy-a / process_port` | 2 tick |
  | `legacy-c / process_port` | 1 tick |

- 流量：每 tick 6 个 `business.order` 请求，每副本容量 3；路由器按发布器健康集合交错分配，
  容量不足计 `dropped`，发到地面真值坏副本计 `failed`。
- 另含两条对照路线：**③ 严格策略**（编译期拒绝降级绑定）与
  **④ 朴素记账**（`unknown_as_healthy` + 关闭 epoch 栅栏 + 宽松计数，模拟常见错误发布器）。

### 实测对比结果（`python -m probe_drill compare`，Python 3.11）

| 指标 | ① 先换探针 | ② 先迁服务 | ③ 严格拒绝 | ④ 朴素记账 |
| --- | --- | --- | --- | --- |
| 最终结局 | blocked_rolled_back | blocked_rolled_back | **refused** | blocked_rolled_back |
| 升级批次 | 1/3（过闸 0） | 3/3（过闸 3） | 0/3 | 3/3（过闸 3） |
| 首次升级 tick | 4 | 1 | — | 4 |
| 首次确认业务故障 tick | 7 | 10 | — | 7 |
| 检测延迟 | **3 tick** | 9 tick | — | 3 tick |
| 回滚 / 恢复 tick | 8 / 11 | 11 / 14 | — | 8 / 11 |
| 业务请求失败 | **0** | 26 | 0 | 18 |
| 容量不足丢弃 | 0 | 30 | 0 | 0 |
| **业务死副本被误计健康（副本-tick）** | **0** | **25** | **0** | **16** |

解读：

- **先换探针**把爆炸半径限制在 B0 的 2 个副本；关键失败信号虽迟到 3 tick，但 epoch 栅栏 +
  UNKNOWN 保守核算让 `modern-a` 在证据到达前既不计健康也不放流量，`legacy-a` 则始终只是
  `proxy_only`。t=7 失败到达 → 闸门 BLOCK → 回滚，**误算 0、业务失败 0**。
- **先迁服务**的整个迁移窗口（t=1–7）只有旧进程+端口信号，6 个坏副本全部被旧口径计为健康，
  三批放行，累计 **25 个副本-tick 误算、26 个业务请求打到坏副本**；换探针后又因迟到
  （t=8 换发，失败结果 t=10 才到齐）在 t=8–12 出现 30 个请求因无业务认证副本而丢弃；
  直到 t=10 才确认故障并回滚。
- **严格策略③**在编译期就对 3 个旧节点给出 `cannot_release`，零变更零暴露——
  说明三态分类可以把风险挡在发布动作之前。
- **朴素记账④**证明：即便装了新探针，若把迟到/缺失当健康、不做 epoch 栅栏，
  失败信号到达前仍会误算 16 个副本-tick、产生 18 个失败请求——这正是本演练器要消除的反模式。

此外，`tests/test_drill.py::test_late_delay_sweep_preserves_safety_invariant`
把关键失败信号延迟从 0 扫到 8 tick，严格核算下误算与失败请求恒为 0。

---

## 5. 代码结构

```
probe_drill/
  model.py      # 枚举与数据结构：探针种类、代际、契约、能力画像、计划、观测、事件
  compiler.py   # 探针编译器：契约 × 能力 -> CompiledPlan + 三态 Fidelity
  spec.py       # JSON 规格加载（纯数据，不执行）
  bus.py        # 观测总线：按脚本延迟交付（迟到 / 乱序）
  world.py      # 地面真值集群：进程 / 端口 / 每类请求的真实能力、升级与回滚
  publisher.py  # 发布器：三值健康、认证级别、epoch 栅栏、健康计数、闸门、发布评估
  scenarios.py  # 两代混跑 + 迟到 + v2 业务故障的确定性场景
  drill.py      # 离散时钟演练引擎、单路线运行、四条路线对比
  report.py     # 中文文本 / Markdown / JSON 报告
  cli.py        # 命令行：compare / run / compile
tests/          # 33 个 unittest（编译器、总线/发布器、端到端演练、规格、CLI）
specs/          # 示例就绪规格（宽松降级 / 严格拒绝）
results/        # 最近一次 compare 的报告与完整 JSON
run_drill.py    # 脚本式入口（python run_drill.py compare）
```

## 6. 扩展方式

- **自定义探针契约**：写一个 `specs/*.json`（见示例），用 `python -m probe_drill compile`
  查看逐节点编译结果；契约支持任意 `request_classes`，节点可用 `supported_requests`
  声明只能跑其中一部分（编译器会对部分覆盖出 `DEGRADED`）。
- **自定义演练脚本**：用 `scenarios.make_scenario(...)` 覆盖批次、迟到表、负载、容量、
  时钟长度，再调 `drill.run_drill(Strategy.PROBE_FIRST|SERVICE_FIRST, scenario,
  publisher_policy=..., compile_policy=...)`。
- **接入真实探针**：`World.evaluate_step` 是地面真值适配器；把 `ObservationBus.emit`
  的观测来源换成真实探针代理回传即可，发布器 / 闸门 / 演练核算逻辑无需改动。

## 7. 测试

```bash
$ python3 -m unittest discover -s tests -t .
..................................
----------------------------------------------------------------------
Ran 33 tests in 0.08s

OK
```

测试覆盖：编译器三态与部分能力覆盖、JSON 规格与 CLI 退出码、迟到交付与乱序取新、
epoch 栅栏丢弃旧纪元证据、过期转 UNKNOWN、降级代理不计严格健康、朴素反模式、
canonical 场景两条路线的锁定指标、严格拒绝、确定性复现、0..8 tick 延迟扫描不变量、
报告产物落盘。
