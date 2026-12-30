---
title: NEXUS Gate 体系 — 声明式门禁引擎
description: 从信息路由到执行路由,场景门禁强制执行(替代靠自觉)
updated: 2026-12-24
---

# NEXUS Gate 体系

> 🔧 Task630 迁移注记：本目录正源位于 pip 包 `nexusos-gate`（`pypi/nexusos-gate/src/nexusos_gate/etc/gates/`），旧位 `nexusos_xdr/etc/gates/` 为指向此处的 symlink（旧 import 路径零破坏）。

> 把 CONSTRAINT 从「读规则靠自觉」升级到「过门禁强制执行」。解决根本问题「规则存在≠规则执行」——约 60 处必做规则此前仅 done 的 4 处有硬拦。
> 设计文档:`../../../../../../nexus-gate-design/2026-07-29-nexus-gate-design.md`

## 架构(三层,可迭代核心)

```
gate_engine.py          ← 调度核心(只管加载YAML+分发插件+汇总,不含检查逻辑)
etc/gates/<场景>.yaml   ← 声明层:场景门禁清单(required_context + items)
etc/gates/_checks/*.py  ← 检查插件(每个文件一个检查类型,启动自动发现)
```

**核心准则(用户强调)**:可迭代性——加新场景/新检查类型不动 engine 核心。检查逻辑独立成插件。

## 当前场景（11 个；261023 实测 10 个，sensitive_request 为 2026-12-24 新增）

| 场景 | 触发 | YAML | 状态 |
|------|------|------|------|
| done | POST /callback(服务端自动) | done.yaml | ✅ 已迁移 |
| init | POST /session/register 后 | init.yaml | ✅ 在用 |
| dispatch | POST /dispatch 前 | dispatch.yaml | ✅ 在用 |
| persist | 用户说"落盘"后 | persist.yaml | ✅ 在用 |
| code | git commit 前 | code.yaml | ✅ 在用 |
| deploy-sync | 部署后文档同步检查 | — | ❌ 已退役（2026-11-24，长期零运行；定义与 `_checks/deploy_synced.py` 已移出，可从版本历史恢复） |
| loop_start | LOOP 全自动启动门禁 | — | ❌ 已退役（2026-11-24；定义已移出，可从版本历史恢复） |
| loop_complete | LOOP 退出前出口门禁 | — | ❌ 已退役（2026-11-24；同上） |
| state_transition | LOOP 状态机转换合法性 | state_transition.yaml | ✅ 在用 |
| user_decision | 发待决/画像代决前门禁 | user_decision.yaml | ✅ 在用 |
| sensitive_request | 敏感操作申请登记时的留痕（守卫 `sensitive_ops_guard._gate()` 直接调，失败只记不拦） | sensitive_request.yaml | ✅ 在用 |

## 怎么加新场景(3 步)

1. 写 `etc/gates/<场景>.yaml`(含 required_context + items)
2. 如需新检查类型 → 往 `_checks/` 加插件 .py(见下)
3. 更新 `gate-triggers.yaml`(动作→场景映射,阶段4)；由代码直接调用、没有触发信号的场景（如 sensitive_request）不用进 triggers

### YAML 规范

```yaml
version: 1
scenario: my_scene
description: 场景描述
required_context:
  - {name: field1, desc: "说明", required: true}
items:
  - id: X1
    name: 检查项名
    auto: true                # false=manual 只列 reminder 不检查
    severity: REJECT          # REJECT(硬拦)/ WARN(软警告)
    check:
      type: field_check       # 对应 _checks/field_check.py
      jsonpath: field1
      min_len: 1
```

## 怎么加新检查类型(1 步,engine 零改动)

往 `_checks/` 丢一个 .py,导出 `check(params, context, agent) -> (bool, str)`,重启 xdr。

```python
# _checks/my_check.py
"""检查类型: my_check — 一句话说明用途"""
def check(params, context, agent):
    """
    params: YAML check 段的参数(引擎已解析 {var} 占位符)
    context: gate 调用时 Agent 传入(required_context 声明的字段)
    agent: 调用方 agent 名
    返回: (passed: bool, detail: str)
    """
    value = context.get(params.get("field", ""))
    return bool(value), f"值={value}"
```

- 文件名 = 检查类型名(YAML `type: my_check` → `my_check.py`)
- 不导出 `check` 函数的 .py 被忽略(防误加载)
- 加载失败的插件记 WARN 跳过(不崩 engine)

## 内置检查插件(51 个)

| 插件 | 检查类型 | 用途 | 用于 |
|------|---------|------|------|
| field_check | 字段非空/长度 | context 字段 len 检查 | G1 files/G2 summary/G3 experiences |
| files_exist | files[] 逐条存在性 | 防幽灵路径（Task898 三级解析 + 2611111773 尾部行内注解剥离：done 回调 files 带「路径（备注）」形态时注解吃进路径误判） | **G1** |
| line_count | 文件行数 | 文件 ≥N 行 | G4 report.md≥30 |
| file_exists | 文件/glob 存在 | 路径或 glob 匹配 | 通用(后续 P1/D1) |
| command | 跑命令判 rc | subprocess + 退出码 | 通用(后续 I3/C5) |
| concurrency_declared | 并发考虑声明 | 三路证据(非代码豁免/`[concurrency:...]`/test_*concurrency* 陪跑) | **C17**（WARN；池 #212） |
| report_schema | 机读状态块 | 尾部围栏含 status 行即认(语义宽容 2611111749:done=complete 同义收编、NEXUS 标记行/围栏方言不强制、next_steps 认多行列表;失败 detail 分围栏/status/next_steps 精准报) | **G12** |
| task_subgraph_connected | 任务子图连通 | 产出登记段+任务目录 .md 全覆盖(wikilink 覆盖判定走 _vaultlink 行级围栏解析:行内 ``` 提及不当开栏,池 #826③) | **G14** |
| kimi_probe | Kimi 系派单前探活 | 目标是 kimi / kimi2 时：另一个 Kimi 名下有在途任务、或额度探活被拒就拦下并说清怎么办；探不出来放行并留痕；不自动换号换人（任务 2611270076；新检查插件在总线进程启动时加载——加插件后要让总线那一路也用上，须先重启总线、后落配置） | **D11** |
| peak_hours_ds | DeepSeek 高峰时段不派 | 目标是 ds / ds2、且此刻在北京时间周一至周五（不含 `etc/cn-holidays.txt` 里的节假日）09:00–12:00、14:00–18:00（含起点不含终点）时拦下并提示换人；上下文带 `allow_peak_ds=1` 时放行并留提醒；其它目标「不适用」；不自动换人。节假日清单一行一个日期，每年按国务院办公厅通知维护（任务 2611270094；新检查插件在总线进程启动时加载——同 D11，须先重启总线、后落配置；测试可用环境变量 `NEXUS_GATE_NOW` 把「现在」定在某个时刻） | **D12** |
| inflight_owner_confirm | 多开实例初始化时在途单归属确认 | init 场景里，身份在名单（参数 multi_instance_agents）里的多开实例自动列出它名下「可能还需要有人接收」的任务——非终态的，以及近 terminal_window_hours 内被判超时或失败的——末尾带一句固定口径：接收人只认用户指定。只提醒，不改任务状态（任务 2612082071；WARN） | **I10** |
| loop_anchor | 进 LOOP 必须有通过检查的 LOOP.md | 目标状态是 S2 时，本会话的 LOOP.md 必须通过锚点工具的 start 检查；之后每推进一步（S3 到 S9）LOOP.md 必须还在、还在跑、还写着当前步骤；出口与澄清（S0、S1、S10、S11）跳过；目标状态是暂停（S8）时不拦（任务 2612111839）。2026-12-11 起不通过即硬拦，是用户当天对这一项的明确同意（任务 2612111837）；不在 LOOP 里的会话按未进 LOOP 的状态调（S0 到 S1），这一项不检查 | **ST3** |

### 2026-12-10 至 12-11 的改动（任务 2612082071、2612111836、2612111837、2612111839）

- 交卷门禁三项由硬拦降为提醒（用户 2026-12-11 裁定）：产出登记链接（G14，插件 task_subgraph_connected）、机读块（G12，插件 report_schema）、断链（G11）。经验回填（G10）仍是硬拦。
- 修四处误判（只修错，不改规则）：files_exist 加第四级解析，相对路径按任务目录再试一次，执行者写 output/files/… 这种任务目录相对写法不再整批报不存在；report_schema 认行尾注释；e2e_suite_evidence 判「系统改动单」时，系统字样所在的小句如果是否定语境（不适用、无需、非 NEXUS 系统这类）不计入；派单门禁 D4 的依据词要落在带单位数字的同一行或上下两行之内，D10 的「单变量」要构成声明（以「单变量」为题的段头，或以「单变量声明／单变量铁律」开头的条目）。
- 状态门禁第三项（ST3）由提醒改为硬拦，并去掉原先到 12-14 的宽限期降级；目标状态是暂停时不拦。
- 初始化门禁加第十项（I10）：多开实例初始化时在途单归属确认。
- 派单门禁与交卷门禁的配置里还有别的会话未提交的 D13、D14 两项（涉仓任务书声明、部署类任务书对齐声明），以工作区为准。
- 插件数量以 `_checks/` 目录为准（2026-12-11 共 57 个 .py，含下划线开头的内部辅助模块）。

## 门禁分级

- **REJECT(硬拦)**:动作本身不成立/产出根本缺失(如 files 空、report 不存在)。gate 返回 passed=false,动作被拒。
- **WARN(软警告)**:动作成立,附属质量项没做(如 experiences 空、README 未同步)。passed=true 但记录漏项,供监控发现。

## 怎么调试

```bash
cd 05-System/自动化脚本/nexusos_xdr
# CLI 直接跑(不走 MCP)
python3 gate_engine.py done '{"task_id":"t","files":["a"],"summary":"xxxxxxxxxx","task_path_report":"/etc/hosts"}'
# Python 交互
python3 -c "import sys;sys.path.insert(0,'.');from gate_engine import check;import json;print(json.dumps(check('done',{...}),ensure_ascii=False,indent=2))"
# 跑回归测试
python3 test_gate_engine.py
```

## 诚实边界(不 gate 的)

以下靠人工 review / brainstorming,不进 gate(无法客观自动判定,强拦会误报):
- DRY(是否为单用途引入抽象)
- 阈值掩盖(改阈值的目的)
- 架构优雅(主观判断)

## 观测层(阶段4,待实现)

`gate-triggers.yaml` 定义"动作→必须先过的 gate"映射。xdr 监测动作信号,grace_seconds 内无对应 gate 调用 → 告警"漏调"。nexus-monitor check_M8 算规则执行率。

## 怎么退役

删 YAML + 删插件,engine 自动失效(下次重启不加载)。`/callback` 的 done gate 有降级保底(import 失败时 fallback 到旧 `_run_done_gate`)。

## 关联

- 设计文档:`nexus-gate-design/2026-07-29-nexus-gate-design.md`
- 阶段1计划:`nexus-gate-design/2026-07-29-nexus-gate-plan-phase1.md`
- 回归测试:`nexusos_xdr/test_gate_engine.py`(8 用例,旧 `_run_done_gate` 快照对比)
- 上游集成:`nexusos_xdr/mcp_server.py`(/callback 调 engine + gate_check MCP 工具)
