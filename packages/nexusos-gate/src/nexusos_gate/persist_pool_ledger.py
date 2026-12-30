#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""persist_pool_ledger.py — persist 场景的 WARN 项留痕：默认只记事件流，不入池。

2026-12-20 用户裁定（任务 2612181206）：门禁告警只记事件流、不入池——替代 10 月的
「WARN 产生即自动登记进池 + 同项通过后自动销账」（池 #352 用户裁定 B）。原因：它与 12-19 定的
「体系管理类原则上不入池」冲突，这类自动登记行在池里越积越多，12-20 刚搬走 155 条闭环行。

现行机制（默认，POOL_WRITE_ENABLED = False）：
  1. persist gate 结果含 fail 且 severity=WARN 的项 → 每个失败项发一条事件进事件流
     （nexusos_xdr.session_state.emit_system_event）。事件类型沿用现成的 gate_warn；detail 以
     [gate-<项号>] 开头，带原来写进池行的那句说明——原来靠这个标签搜池行，现在靠它搜事件流。
     P4 按目录拆成多条，与从前登记池行同口径。
  2. 不写池，也就没有「通过后自动销账」——同项通过只是不再产生新事件。

旧路径（POOL_WRITE_ENABLED = True，默认不走，留作回退）：
  1. persist gate 结果含 fail 且 severity=WARN 的项 → 在 06-Memory/未决问题池.md
     「gate 自动登记」段追加一行（编号走 pool-next-id.sh 原子取号 + --check 防占）。
  2. 同 tag + 同关键（目录/项名）已有未闭环 gate 行 → 不重复登记（#723 起跨 agent 去重）。
  3. 后续任意 agent persist 同项 pass 时 → 池内同 tag+关键 的未闭环 gate 行自动标闭环
     （状态 待办→✅已闭环，闭环注记写进备注格，闭环后仍是七格规范行；P4 额外要求目录 ∈ 本次 touched_dirs）。
     人工行/非 gate 告警行类型列不是 gate告警，不会被误闭环（#723 缺陷③放宽判据）。

写入纪律（旧路径；池 #124 前科 + #723 统一通道）：
  - 登记与销账全部走 pool_write_channel（= pool-safe-write.sh 同款 .pool-write.lockdir
    mkdir 锁 + 写后行数校验 + ~/.pool-write.log 写痕），锁只此一把，不再 flock 旁路直写；
  - 登记=行级追加，销账=锁窗口内「读行→只动目标行→原子 replace」（并发不互吞行）。

gate_engine.check() 在 persist 场景结果汇总后调用 sync()（fail-open）。
"""
import os
import subprocess
import sys

from datetime import datetime
from pathlib import Path

from nexusos_gate import pool_write_channel

POOL_REL = os.path.join("06-Memory", "未决问题池.md")
SECTION_HEADER = "## gate 自动登记（persist 台账，Task1879-B）"
TABLE_HEADER = ("| # | 问题 | 类型 | 提出时间 | 提出会话 | 状态 | 备注 |\n"
                "|---|------|------|----------|----------|------|------|\n")
OPEN_STATUS = "待办"
CLOSED_STATUS = "✅已闭环"  # 状态格固定选项；老写法是裸 ✅（迁移时按「原状态」留痕）
GATE_ROW_TYPE = "| gate告警 |"  # gate 自动登记行的类型列专属标记（#723 闭环判据：防误闭环人工行）

# 2026-12-20 用户裁定：门禁告警只记事件流、不入池。
# False = 现行口径（WARN 项各发一条事件，不写池）；True = 旧路径（自动登记进池 + 通过后自动销账）。
# 默认不走旧路径，留着方便回退——要回退就把这里改成 True（旧路径的用例还在，见 test_2611110941）。
POOL_WRITE_ENABLED = False
# 现行口径下 WARN 项发的事件：类型沿用 Task1704 给 WARN 命中定的现成类型，target 标明来自 persist 场景
WARN_EVENT_TYPE = "gate_warn"
WARN_EVENT_TARGET = "gate-warn:persist"
WARN_EVENT_NOTE = "（persist 门禁告警：只记事件流不入池，2026-12-20 用户裁定）"


def _next_id_script(vault_root: str) -> Path:
    """取号脚本定位（1959 单3 参数化）：

    env NEXUS_POOL_NEXT_ID_SCRIPT（支持 ${NEXUS_VAULT_ROOT}/${NEXUS_HOME} 占位）
    > vault 布局组合路径（私人深链默认，示例配置见 etc/checks/examples/）。
    不存在由 _next_id 调用方 skip（fail-open WARN，不炸 sync）。
    """
    explicit = os.environ.get("NEXUS_POOL_NEXT_ID_SCRIPT", "").strip()
    if explicit:
        import nexusos_common as _nxc
        return Path(_nxc.expand_env(explicit))
    return Path(vault_root) / "05-System" / "自动化脚本" / "pool-next-id.sh"


def _pool_path(vault_root: str) -> Path:
    return Path(vault_root) / POOL_REL


def _next_id(vault_root: str) -> int:
    """pool-next-id.sh 原子取号 + --check 防占（被占重取一次）。脚本缺失 → ValueError 由调用方转 skip。"""
    script = _next_id_script(vault_root)
    if not script.is_file():
        raise ValueError(f"pool-next-id 脚本不可用: {script}（env NEXUS_POOL_NEXT_ID_SCRIPT 可直指）")
    env = dict(os.environ, NEXUS_VAULT_ROOT=vault_root)
    for _ in range(3):
        out = subprocess.run(["bash", str(script)], capture_output=True, text=True,
                             env=env, timeout=10)
        nid = int(out.stdout.strip())
        chk = subprocess.run(["bash", str(script), "--check", str(nid)],
                             capture_output=True, env=env, timeout=10)
        if chk.returncode == 0:
            return nid
    raise RuntimeError("pool-next-id 连续取到被占用号")


def _row(nid: int, tag: str, subject: str, agent: str, note: str) -> str:
    today = datetime.now().strftime("%Y-%m-%d")
    return f"| {nid} | {tag} {subject} | gate告警 | {today} | {agent}-gate | {OPEN_STATUS} | {note} |\n"


def _p4_dir_entries(detail: str) -> list:
    """把 P4 的 '…: d1: reason; d2: reason' detail 拆成 (dir, reason) 列表。"""
    entries = []
    body = detail.split(":", 1)[1] if ":" in detail else detail
    for seg in body.split(";"):
        seg = seg.strip()
        if not seg:
            continue
        d, _, reason = seg.partition(":")
        entries.append((d.strip(), reason.strip() or "README 待同步"))
    return entries


def _warn_tag(r: dict) -> str:
    """WARN 项的留痕标签 [gate-<项号>]：池行与事件共用同一个，按它搜两边都对得上。"""
    return f"[gate-{r.get('id', '?')}]"


def _warn_subjects(r: dict) -> list:
    """一个 WARN 项 → [(说明, 关键)]。

    P4 按目录拆成多条（关键 = 目录，旧路径销账时拿它对本次 touched_dirs），其余一项一条（关键 = 项名）。
    """
    name = str(r.get("name", ""))
    detail = str(r.get("detail", ""))
    if r.get("id") == "P4":
        return [(f"{d} README 待同步（{reason[:80]}）", d)
                for d, reason in _p4_dir_entries(detail)] or \
               [(f"{name}（{detail[:80]}）", name)]
    return [(f"{name}（{detail[:80]}）", name)]


def _load_lines(pool: Path) -> list:
    if not pool.exists():
        return []
    return pool.read_text(encoding="utf-8").splitlines(keepends=True)


def _is_open_row_for(line: str, tag: str, keys: list = None) -> bool:
    """未闭环 gate 行判据（#723 缺陷③：放宽为跨 agent）。

    行首 | + 同 tag + 待办 + 类型列=gate告警；keys 非空时还要求行内含任一 key
    （P4 的目录锚定）。登记行「提出会话=<agent>-gate」只作溯源，不再参与判定——
    登记 Agent 收工后其他 Agent 的 pass 也能闭环其遗留行（池#706/#707/#710
    三行人工收口的根因）。人工行/普通问题行类型列不是 gate告警，天然不匹配。
    """
    if not (line.startswith("|") and tag in line
            and f"| {OPEN_STATUS} |" in line and GATE_ROW_TYPE in line):
        return False
    return not keys or any(k in line for k in keys)


def _append_rows(pool: Path, rows: list):
    """登记=行级追加（含段头补齐），写走统一通道（#723 缺陷②）。

    持 .pool-write.lockdir（与 pool-safe-write.sh 互斥互通）+ 写后校验 +
    ~/.pool-write.log 写痕——P19 对账自然通过，gate 不再自触发 WARN（池#710）。
    """
    with pool_write_channel.pool_write_lock(pool):
        lines = _load_lines(pool)
        buf = []
        if not any(l.rstrip() == SECTION_HEADER for l in lines):
            if lines and lines[-1].strip():
                buf.append("\n")
            buf.append(f"{SECTION_HEADER}\n\n{TABLE_HEADER}")
        buf.extend(rows)
        pool_write_channel.commit_write(pool, "".join(buf), "append")


def _close_line(line: str, note: str) -> str:
    """未闭环 gate 行 → 闭环行（只改字符串，不读写，测试直接调）。

    状态换成固定选项 ✅已闭环，闭环注记写进备注格——闭环后仍是七格规范行
    （老写法把注记甩在收尾竖线之后，整行多出一格）。
    """
    body = line.replace(f"| {OPEN_STATUS} |", f"| {CLOSED_STATUS} |", 1).rstrip("\n")
    head, sep, _tail = body.rpartition("|")
    if not sep or "|" not in head:
        return body + note + "\n"  # 不是表格行：注记跟在行尾
    head = head.rstrip()
    return head + (" " if head.endswith("|") else "；") + note + " |\n"


def _close_rows(pool: Path, tag: str, keys: list) -> int:
    """把匹配 tag+keys 的未闭环 gate 行标闭环（跨 agent，#723 缺陷③）。

    「读→改→写」整段在统一通道锁窗口内完成（并发互关不互吞行，#723 缺陷②），
    replace 落盘带写痕。返回闭环行数。
    """
    closed = 0
    with pool_write_channel.pool_write_lock(pool):
        lines = _load_lines(pool)
        note = f"（{datetime.now().strftime('%Y-%m-%d')} persist gate pass 自动闭环）"
        for i, line in enumerate(lines):
            if not _is_open_row_for(line, tag, keys):
                continue
            lines[i] = _close_line(line, note)
            closed += 1
        if closed:
            pool_write_channel.commit_write(pool, "".join(lines), "replace")
    return closed


def _event_agent(agent: str, context: dict) -> str:
    """发事件用的身份，与 gate_check 事件同一条链：显式身份 > context.agent > 兜底。

    发事件的入口对身份校验失败只返回 False——身份落成兜底标记时事件一条都不落流、也没人报错，
    所以这里复用引擎的单点解析把兜底标记升上去（check() 末尾发 gate_check 事件用的是同一个函数）。
    引擎不可达（纯 gate 包独立部署）时原样返回：那种部署本就写不了事件。
    """
    upgrade = None
    try:
        from nexusos_gate.gate_engine import _upgrade_agent_from_context as upgrade
    except ImportError:  # silent: 纯 gate 包独立部署时没有引擎，升不了身份就按原样发
        upgrade = None
    if upgrade is not None:
        agent = upgrade(agent, context)
    return agent or context.get("agent") or context.get("source") or context.get("caller") or "unknown"


def _emit_warn_events(result: dict, agent: str) -> int:
    """现行口径的留痕：每个 WARN 失败项发一条事件。返回真正落流的事件数。

    发事件本身 fail-open：入口对身份没注册、写盘失败都只返回 False、不抛，这里只计数。
    """
    try:
        from nexusos_xdr import session_state as _ss
    except ImportError:  # silent: 纯 gate 包独立部署时没有事件流模块，没处可记就是 0 条
        return 0
    emitted = 0
    for r in result.get("failures", []):
        if r.get("status") != "fail" or r.get("severity") != "WARN":
            continue
        for subject, _key in _warn_subjects(r):
            ok = _ss.emit_system_event(agent, WARN_EVENT_TYPE,
                                       detail=f"{_warn_tag(r)} {subject}{WARN_EVENT_NOTE}",
                                       target=WARN_EVENT_TARGET)
            emitted += 1 if ok else 0
    return emitted


def sync(context: dict, result: dict, agent: str = "") -> dict:
    """persist gate 结果 → 告警留痕。返回 {registered: n, closed: n}，另带 mode 说明走的哪条路
    （fail-open 由调用方保证）。

    registered / closed 两个键是调用点在读的，留着不动：现行口径不写池，恒为 0，发了几条事件记在
    events_emitted；旧路径（POOL_WRITE_ENABLED 打开）才有登记与销账的非零值。
    """
    agent = agent or context.get("agent") or "unknown"
    if not POOL_WRITE_ENABLED:
        # 2026-12-20 用户裁定：门禁告警只记事件流、不入池——不碰池文件，也不取号。
        return {"registered": 0, "closed": 0,
                "events_emitted": _emit_warn_events(result, _event_agent(agent, context)),
                "mode": "event-only"}

    vault_root = str(context.get("vault_root") or os.environ.get("NEXUS_VAULT_ROOT") or "")
    if not vault_root or not Path(vault_root).is_dir():
        return {"registered": 0, "closed": 0, "skip": "vault_root 不可用"}
    pool = _pool_path(vault_root)
    pool.parent.mkdir(parents=True, exist_ok=True)
    try:
        _next_id(vault_root)  # 前置探测：脚本缺失 → 整体 skip WARN（1959 参数化）
    except ValueError as e:
        return {"registered": 0, "closed": 0, "skip": f"pool-next-id 不可用（{e}）——WARN skip"}

    lines = _load_lines(pool)
    registered = 0
    new_rows = []
    for r in result.get("failures", []):
        if r.get("status") != "fail" or r.get("severity") != "WARN":
            continue
        tag = _warn_tag(r)
        for subject, key in _warn_subjects(r):
            if any(_is_open_row_for(l, tag, [key]) for l in lines) or \
               any(_is_open_row_for(l, tag, [key]) for l in new_rows):
                continue  # 去重：同 tag+同 key 未闭环 gate 行已在池（跨 agent，#723）
            nid = _next_id(vault_root)
            new_rows.append(_row(nid, tag, subject, agent, "自动登记 by gate_engine"))
            registered += 1
    if new_rows:
        _append_rows(pool, new_rows)

    closed = 0
    touched = set(context.get("touched_dirs") or [])
    for r in result.get("failures", []):
        if r.get("status") != "pass":
            continue
        keys = list(touched) if r.get("id") == "P4" else []
        closed += _close_rows(pool, _warn_tag(r), keys)
    return {"registered": registered, "closed": closed, "mode": "pool-ledger"}


def check(params: dict, context: dict, agent: str) -> tuple:
    """nexusos.gate.checks 协议入口（1959 单3 示例化）。

    台账健康检查：vault/脚本不可得 → WARN skip（fail-open，与 sync 同口径）；
    可得 → 池文件存在性 + 未闭环行数报告（事实型，恒 pass，异常态由人工/其他
    check 处置）。示例启用配置见 etc/checks/examples/persist_pool_ledger.yaml。
    """
    vault_root = str(context.get("vault_root") or os.environ.get("NEXUS_VAULT_ROOT") or "")
    if not vault_root or not Path(vault_root).is_dir():
        return False, "persist_pool_ledger: vault_root 不可用（设 NEXUS_VAULT_ROOT）——WARN skip", "WARN"
    try:
        _next_id(vault_root)
    except ValueError as e:
        return False, f"persist_pool_ledger: {e}——WARN skip", "WARN"
    pool = _pool_path(vault_root)
    if not pool.is_file():
        return True, f"池文件未建（{POOL_REL} 首次 WARN 登记时自动创建）"
    open_rows = sum(1 for l in _load_lines(pool) if OPEN_STATUS in l)
    return True, f"池台账在位，未闭环 {open_rows} 行（gate 自动登记段）"


if __name__ == "__main__":
    # CLI 调试：python3 persist_pool_ledger.py '<result_json>' '<context_json>' [--agent <name>]
    # B6（MEM#95841 同族）：本入口也是 agent 身份消费点——复用引擎的单点解析
    # （NEXUS_AGENT env > --agent > cli），不再自带一份 env 兜底（防两处优先级漂移）。
    import json
    from nexusos_gate.gate_engine import _resolve_cli_agent
    _agent, _argv = _resolve_cli_agent(sys.argv[1:])
    _result = json.loads(_argv[0]) if len(_argv) > 0 else {"failures": []}
    _context = json.loads(_argv[1]) if len(_argv) > 1 else {}
    print(sync(_context, _result, agent=_agent))
