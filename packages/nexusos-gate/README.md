---
title: NEXUS Gate 引擎
description: 声明式门禁：场景YAML+checks插件池
updated: 2026-12-30
---

# nexusos-gate

> 2026-12-10 至 12-11 的门禁改动（交卷三项降为提醒、四处误判修复、进 LOOP 检查硬拦、初始化加第十项）记在 `src/nexusos_gate/etc/gates/README.md` 的「2026-12-10 至 12-11 的改动」一节。
>
> 2026-12-12 更新（任务 2612120133；未决池 #2492 后续）：`gate_engine.check()` 在校验必填项之前，把关键字参数里的调用方名并进 context 的一份浅拷贝——不改调用方传进来的字典；context 里已有 `agent` 时不覆盖；关键字参数为空、只有空白、或是兜底标记 `cli` 时不并入，行为与从前逐字相同；事件归因的优先次不变。此后「调用方名只走关键字参数」这种文档写明的调法，在场景把 `agent` 列为必填时也能过门禁（此前会被拦在必填项上，总线内的派单门禁因此从未真正执行，MEM#141692）。用例在 `tests/test_2612120133_agent_kwarg_merge.py`；钉住总线调法的用例在总线包的 `test_2612120133_dispatch_gate_context_pin.py`。命令行门禁每次新进程加载，立即生效；消息总线进程内的那一份要等总线重启。
>
> 2026-12-12 更新（任务 2612120135；未决池 #2486）：未决问题池的全量替换加缩水闸。新内容不足旧行数的十分之一（旧行数不足 20 行不设防）时拒绝替换，带至少 20 个字的理由才放行。判定只有一个地方：`pool_write_channel.py` 里的 `replace_shrink_refusal`，命令行封装 `pool-safe-write.sh` 与 `commit_write(..., allow_shrink="")` 都调它。拒绝发生在留底之前，池一个字节都不动。命令行退出码 7 是这个拒绝，`--allow-shrink "<理由>"` 是放行选项。用例在 `tests/test_2612120135_pool_replace_shrink_guard.py`。

**NEXUS Gate — 声明式门禁引擎（场景 YAML + checks 插件池）**

在多 Agent 体系里，"规则存在 ≠ 规则执行"。nexusos-gate 把「执行关键动作前该检查什么」从自觉变成强制：Agent 在关键动作前调用 `gate_check`，引擎按场景 YAML 定义跑检查插件池，返回 REJECT（硬拦）/ WARN（软警告）分级结果。

> 2026-12-12 更新（任务 2612121530）：检查插件自带的小测试（`src/nexusos_gate/etc/gates/_checks/tests/`，18 份加一份 conftest；经部署目录的符号链接也被 `pytest nexusos_xdr` 收进来）在闸下清点完——三份会对外动作用的换了落点或带理由放行，经部署目录整目录在闸下全绿。这个子目录有两种跑法：经部署目录跑带闸，按真实路径跑不带闸；跟闸打交道的东西都放在它自己的 conftest 里（`_git_in_temp_repos_allowed`、`outbound_allow`），用例模块顶层不写闸的导入。

> 2026-12-12 更新（任务 2612121432；未决池 #2594）：检查脚本 `etc/audit_checks.py` 改成宽松解码——提交里带无效 UTF-8 字节的文本文件不再让它以堆栈退出（从前返回码非零被当成「命中提醒」放行，那一项等于没跑），差异里真有解不了的字节时才在结论行之前印一行提示（几处、在哪些文件；被删掉的文件按它旧文件侧的头认），能严格解码的差异不印——正文自带的替代字符是合法序列，不算解不了的字节（任务 2612121650）。取差异与判差异分开：判定能对着一份现成的差异文本跑（`--diff-file <差异文件>`，或 `--diff-range <提交区间> [--path <模式> …]` 按提交区间取），接口写在脚本文件头；原调法（两个位置参数、读暂存区）照旧。顺带修掉单行小段的表头（git 不写「,1」）上第 18 项会崩的一处。能解码的差异，三项结论与从前逐字相同；取差异那一步 git 自己失败时印一行说明、退出码 2，不再当成没有差异。用例在 `tests/test_2612121432_audit_checks_decode.py`（九条）。
>
> 2026-12-13 更新（任务 2612130131；未决池 #2618）：门禁第 9 项（C9 文档一致性，`etc/gates/_checks/doc_consistency.py`）改成只查本次新增与修改的行——从前按整份文件查，老文件改几行就把它历史上积下的断引用全报出来；现在报出来的每一项带行号（`文件名: L行号: …`），没改动的行里有断引用不再报，新文件每一行都查。改动行取暂存区相对最新提交、不带上下文的差异（`git diff --cached --unified=0 -- <路径>`，与改动清单的兜底取法 `git diff --cached --name-only --diff-filter=d` 同一个口径）；取不到差异、或工作区与暂存区不一致时退回整份查并在结论里注明（多报不漏报）。级别仍是提醒，四类引用的判定规则没动。另加一个验收回放入口：给了 `rev_range`（`A..B`）时内容取区间末提交、改动行取区间差异，不读工作区。新用例在 `_checks/tests/test_2612130131_doc_consistency_changed_lines.py`（13 条），对改前 12 红 1 过、对改后 13 过；既有的 `_checks/tests/test_oss_checks.py` 15 条照旧全过。

## 核心特性

- **声明式场景定义**：每个门禁场景一个 YAML（示例见随包的 etc/checks/examples/），含 required_context 校验 + 检查项列表
- **插件池自动发现**：`etc/gates/_checks/` 下 46 个检查插件按文件名自动装载，覆盖对抗式审查、README 同步、MEM 查询留痕、验证证据等维度
- **分级语义**：REJECT（产出缺失，硬拦截）/ WARN（附属质量，记录后放行）
- **CLI + Python API 双入口**：脚本可 `python3 -m nexusos_gate.gate_engine <scenario> <json> [--agent <name>]`（CLI 落流身份，见下），代码可 `from nexusos_gate import gate_check`
- **Fail-open 告警写 PG**：psycopg2 为可选依赖，缺失时门禁仍可用，仅失去告警落库能力

## 安装

```bash
# 发布至 PyPI 前：本地路径安装（仓库根目录执行；三包目录并列时同命令安装三件套）
pip install ./nexusos-gate
pip install ./nexusos-gate ./nexusos-mem ./nexusos-xdr   # 三件套一条命令（1597 干净 venv 实证口径）
```

要求 Python >= 3.10。运行时唯一硬依赖是 `pyyaml>=5.4`。

PyPI 发布后可用 `pip install nexusos-gate`（当前包未发布，请勿直接照抄该命令）。

本包**没有** `[full]` extras（extras 是 nexusos-mem 的 BGE 向量能力，见 nexusos-mem README）。

## 快速上手

```python
from nexusos_gate import gate_check

result = gate_check(scenario="minimal", context={
    "report_path": "output/report.md",
})
# result = {"passed": bool, "failures": [...], "hard_fails": [...], "warns": [...]}
if not result["passed"]:
    ...  # 补齐 REJECT 项后重过；WARN 项记录继续
```

安装后导入首验（1597 实证命令）：

```bash
python -c "import nexusos_gate; print('ok')"
```

CLI 方式（shell / pre-commit hook 适用）：

```bash
NEXUS_GATES_DIR=$(python3 -c 'import nexusos_gate,os;print(os.path.join(os.path.dirname(nexusos_gate.__file__),"etc/checks/examples"))') \
  python3 -m nexusos_gate.gate_engine doc_consistency '{}' --agent your-agent

# 身份落流：CLI 直跑时用 --agent / NEXUS_AGENT 指明真实 Agent 名（2611172047 B6）
# 优先级：显式 NEXUS_AGENT > --agent <name> > 兜底 "cli"（cli 未注册→事件不落流但判定不变）
NEXUS_AGENT=zcode python3 -m nexusos_gate.gate_engine state_transition '{"from_state":"S4","to_state":"S5","session_id":"s1"}'
python3 -m nexusos_gate.gate_engine state_transition '{"from_state":"S4","to_state":"S5","session_id":"s1"}' --agent zcode
```

环境变量（常用）：

| 变量 | 默认值 | 作用 |
|------|--------|------|
| `NEXUS_GATES_DIR` | （无，必需时显式指定） | 场景 YAML 目录（随包的 etc/checks/examples/ 可作模板） |
| `NEXUS_VAULT_ROOT` | env > 包位置哨兵推导 > 空串 | Vault 根目录（vault 类检查插件用，干净环境可缺省） |
| `NEXUS_AGENT` | （无 → 兜底 `cli`） | CLI 落流身份（写成真实 Agent 名才写进事件流/参与 GATE_GRACE 配对）；优先级 显式 env > `--agent` > `cli`（2611172047 B6） |

## 通用示例场景（examples/）

包内不绑定任何具体业务流程——随包的 `etc/checks/examples/` 提供 4 个通用示例（`config_key_refs` / `doc_consistency` / `e2e-paths` / `persist_pool_ledger`），用 `NEXUS_GATES_DIR` 指向安装目录下的该路径即可运行。其中 `persist_pool_ledger` 示例查的是 2026-12-20 之前「告警自动入池」留下的台账行；那之后落盘门禁的 WARN 项只记事件流、不入池（用户裁定，任务 2612181206），本机没有部署这个示例，留着只作写法参考。写你自己的门禁 = 在任意目录加一个场景 YAML（场景名 + required_context + 检查项），可选地往 `_checks/` 放检查插件（引擎自动发现），无需改引擎代码：

```bash
export NEXUS_GATES_DIR=/path/to/your/gates   # 场景目录（随包的 etc/checks/examples/ 可作模板）
gate_check(scenario="your_scenario", context={...})
```

## 依赖分层

| 层 | 内容 |
|----|------|
| 硬依赖 | `pyyaml>=5.4`（gate_engine 顶部 import，缺失即退出） |
| 可选依赖 | `psycopg2-binary`（仅检查插件告警写 PostgreSQL 用，fail-open） |
| 包结构 | `gate_engine.py` 调度核心 + `_checks/` 通用插件池（场景 YAML 不随包，examples/ 提供模板） |

## 与另两件的关系

nexusos-gate 是三件套中**最独立**的一个：只依赖 pyyaml，可单独 pip 安装使用。nexusos-xdr 在 dispatch/callback 等关键链路上调用本包做门禁校验；nexusos-mem 与本包无直接依赖（仅检查插件可选地查询 MEM 知识库留痕）。

## 测试分组先按包（任务 2612130228，2026-12-13）

C5 的分组脚本 `scripts/staged_tests_grouped.py` 从只按文件名分组改成**先按包、包内再按文件名**。来由：不同包的用例落在同一次 pytest 会话里会互相干扰——总线包测试目录的 conftest 在 `pytest_configure` 里装「测试进程对外零副作用」的闸，那是会话级的，同组里知识库包连本机数据库、起本机端口接口实例的用例全被挡下（九份并在一组 8 败 5 错；逐对组合只有「知识库包 + 总线包」失败）。认包的规则两条：路径里 `pypi` 后面那一段是包名；否则脚本总目录后面的第一级目录算一个包（文件直接放在脚本总目录下的归 `scripts-root`）；都不认得的归 `other`。只有一个包时输出、时限与改前逐字相同；有两个以上的包时组名那一行用方括号写出包名，脚本自己设总上限 100 秒（C5 的时限 120 秒不用调），到点没跑的组按失败处理并写明。结论行 `C5: groups=N result=…` 的格式不变。pytest 的导入方式与 `test_env()` 的隔离一字未动。用例在 `tests/test_2612130228_c5_group_by_package.py`；根因证据在 `task/2612130228-c5-group-by-package/output/files/rootcause.md`。

## License

MIT License。详见仓库根目录 [LICENSE](./LICENSE)。

## 2026-11-19 变更（2611190910 / task 2611191111）

- **CLI 身份链第四档**：`显式 NEXUS_AGENT > --agent > context.agent（新增）> cli 兜底`——裸调（无 env/flag）时若 context JSON 带 agent 字段则以其落流，gate 事件不再因 'cli' 未注册而丢失。仅在兜底档生效，不改变既有三态优先级。

- 2026-11-30 晚：dispatch.yaml 追加 D12（peak_hours_ds）；实测高峰派 ds、ds2 被拦，测试 38 加 128 全过。
