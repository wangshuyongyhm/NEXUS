#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
task_state.py — nexusos-xdr 单任务状态管理

状态机: PENDING → RUNNING → DONE | FAILED | TIMEOUT | CANCELLED
落盘:   $NEXUS_HOME/xdr/tasks/<task_id>.json（1960 迁自 ~/.hermes/xdr-tasks）

复用 nexus_mem_utils.atomic_write_json / safe_read_json 保证原子写。

作者: ZCode Agent
日期: 2026-07-13
"""

import sys
import os
import re
import time
import fcntl
import logging
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

logger = logging.getLogger("task_state")

# 复用 nexus_mem_utils（在 自动化脚本/ 目录）
_SCRIPT_DIR = Path(__file__).resolve().parent
_AUTO_DIR = _SCRIPT_DIR.parent  # 自动化脚本/
# Task 282 P2-3: sys.path 初始化改用 nexus.paths_setup 单源（原 2 行 hack 删）
from nexusos_xdr import _vault_env as _ve  # Task668: 包内自足（干净环境 no-op）
_ve.setup_sys_path()

from nexusos_xdr._mem_compat import MEM_MISSING_MSG  # Task1597: mem=[mem] extra 容错
try:
    from nexusos_mem.nexus_mem_utils import atomic_write_json, safe_read_json  # Task668 ②: 包路径（原平铺名 vault 级外泄）
except ImportError:
    # mem 缺席（干净环境单装 xdr）：import 不炸，读写任务台账时才报安装指引
    def atomic_write_json(*_a, **_k):
        raise RuntimeError(MEM_MISSING_MSG)

    def safe_read_json(*_a, **_k):
        raise RuntimeError(MEM_MISSING_MSG)

# === 常量 ===
# 1960：默认值迁 .nexus/xdr/tasks（design §2.1 行2，经 nexusos_common 锚点）
STATE_DIR = Path(os.environ.get("NEXUS_XDR_TASK_DIR") or _ve.subpath("xdr/tasks"))

# 合法状态（状态机终态用集合做快速检查）
TERMINAL_STATES = {"DONE", "FAILED", "TIMEOUT", "CANCELLED"}
# S3 (Task315): 终态原因类型化——纯增量字段，status 枚举一律不动
# （哨兵 should_fire.py 硬编码 status ∈ TERMINAL_STATES，动枚举=全线炸）。
# completed=正常完成 / error=小弟自报失败 / aborted=用户取消 /
# timeout=墙钟超时 / cap_exceeded=step/cost cap 强杀 /
# interrupted=执行体死亡合成（Harness 式：下一个活着的读者合成） /
# unknown=历史数据或未传参 /
# done_after_timeout=Task576 例③: TIMEOUT 终态后真 done 迟到合并
# （终态不迁移，只升级原因+done_late 标志，见 merge_late_result） /
# delivery_failed=P0-1 ACK 链（2611111762）：两投均无回执且无进度物证
# （与 error 区分——投递层失败非执行层失败，运维口径不同）
END_REASONS = {
    "completed", "error", "aborted", "timeout",
    "cap_exceeded", "interrupted", "unknown", "done_after_timeout",
    # P0-1 (2611111762): 两投均无回执无物证（投递层失败，与 error 区分）
    "delivery_failed",
    # P0-2 (Task 2611111759): REJECT 硬拦——done 回调后台 gate 发现 REJECT 级 fail
    # → end_reason 翻 gate_blocked（status 仍 DONE、result 不动）。非终态失败语义：
    # 出路=owner 认领行 + need_decision 回调 + 触发快照（p02_hardblock），
    # blocked≠死——owner 修复产出重过 done gate 即认领清账。
    "gate_blocked",
    # 2612111838 第一件：巡检推定完成——执行者一直没交卷，超时后巡检看到产出齐备
    # 才推定 DONE（status 仍是 DONE，靠这个原因值区分「交卷完成」与「推定完成」）。
    "patrol_inferred",
    # 2612111838 第三件：FAILED 之后带凭据的 done 回调确实到达——单子改回 DONE
    # （回到待验收），原因记 done_after_failure（done_late 标志照记）。
    "done_after_failure",
    # 2612111843 第三件：派单门禁硬拦——单子没派出去，如实记成失败并写明被哪几项拦。
    # 改前这个值不在白名单里，写入被拒、台账停在待派、还留在在途清单。
    "dispatch_gate_blocked",
}
# Task594: 终态默认映射（update_status 漏传 reason 时的兜底，对齐主流传参统计）
_DEFAULT_END_REASONS = {
    "DONE": "completed",
    "FAILED": "error",
    "TIMEOUT": "timeout",
    "CANCELLED": "aborted",
}
# P1-5 修正: PENDING 也允许直接 FAILED/TIMEOUT（dispatchd 异常可能发生在 RUNNING 之前）
VALID_TRANSITIONS = {
    "PENDING": {"RUNNING", "CANCELLED", "FAILED", "TIMEOUT"},
    "RUNNING": {"DONE", "FAILED", "TIMEOUT", "CANCELLED"},
    # 1401-d2: TIMEOUT→DONE 单向矫正——done 回调迟到时 status 修正为 DONE。
    # Task576 的 merge_late_result 保留 result 但 status 仍 TIMEOUT → 51% 误报
    # （消费方读 status 看到 TIMEOUT 以为失败，实际已完成）。仅此一个方向：
    # DONE 不可回退；CANCELLED 不矫正（语义明确，迟到 done 走 merge）。
    "TIMEOUT": {"DONE"},
    # 2612111838 第三件: FAILED→DONE 单向矫正——判失败之后执行者的交卷确实到了
    # （带合法凭据的 done 回调），单子改回 DONE 回到待验收，主控可以正常签收。
    # 背景：步数上限误杀的 5 张单执行者后来都交了卷，台账却永远记着失败、签收不了。
    # 和 TIMEOUT→DONE 同一个做法（原因强制 done_after_failure，照记 done_late）。
    # 只放 FAILED：CANCELLED 是用户取消的，迟到 done 仍走 merge_late_result。
    "FAILED": {"DONE"},
}

# P2-4: task_id 格式校验（防路径遍历）
_TASK_ID_RE = re.compile(r"^[a-zA-Z0-9_\-]+$")

# 任务默认超时（秒）
DEFAULT_TIMEOUT = 3600  # 60 分钟（T674：1800 误伤 6/25 单，实测任务时长 40-90min 区间）


def now_iso() -> str:
    """UTC ISO 时间戳。"""
    import datetime
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _validate_task_id(task_id: str) -> None:
    """校验 task_id 格式（防路径遍历）。P2-4。"""
    if not _TASK_ID_RE.match(task_id):
        raise ValueError(f"非法 task_id（只允许字母数字下划线连字符）: {task_id}")


def task_path(task_id: str) -> Path:
    """任务状态文件路径。"""
    _validate_task_id(task_id)
    return STATE_DIR / f"{task_id}.json"


def ensure_dir() -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    # 2611230963 戊：台账目录收紧到 0700（内含派单凭据；幂等 chmod，不动内容）
    try:
        os.chmod(STATE_DIR, 0o700)
    except OSError as _ce:
        logger.warning("[task_state] 台账目录收紧权限失败（不阻断）: %s", _ce)


# task 275 P0-2: 跨进程/跨线程排他锁，解决 update_status/append_callback/
# append_warning/save_checkpoint 的 RMW（读-改-写）三方竞争。
# 用 fcntl.flock 锁一个 sidecar `<task_id>.lock` 文件（不污染 state JSON）。
@contextmanager
def _state_lock(task_id: str):
    """排他锁同一任务的状态文件。"""
    _validate_task_id(task_id)
    ensure_dir()
    lock_path = STATE_DIR / f"{task_id}.lock"
    f = open(lock_path, "a+")
    try:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(f.fileno(), fcntl.LOCK_UN)
        f.close()


def create_task(
    task_id: str,
    caller: str,
    callee: str,
    task_path_file: str,
    timeout: int = DEFAULT_TIMEOUT,
    extra: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """创建新任务状态（PENDING）。

    Args:
        task_id: 唯一任务 ID
        caller: 调用方 Agent 名（审批归属）
        callee: 目标 Agent 名
        task_path_file: 任务书文件绝对路径
        timeout: 超时秒数
        extra: 额外元数据（写到 state 里）
    Returns:
        初始化的 state dict
    """
    ensure_dir()
    state: Dict[str, Any] = {
        "task_id": task_id,
        "end_reason": None,       # S3 (Task315): 终态原因（非终态为 None，终态写入）
        "caller": caller,
        "callee": callee,
        "task_path": task_path_file,
        "status": "PENDING",
        "created": now_iso(),
        "started": None,
        "finished": None,
        "duration_sec": None,
        "timeout_sec": timeout,
        "result": None,          # done 后填: {summary, files, output_path}
        "error": None,           # failed/timeout 填错误描述
        "checkpoint": None,      # cancel 前的 tmux 快照
        "warnings": [],          # guards 警告等
        "callbacks": [],         # 收到的 /report 回调记录
        "notify_url": "",        # 缺陷5: webhook 回调（服务重启恢复用）
        # Task 297 P0-1/P0-2: 执行 loop 安全控制统计列
        # （JSON 文件存储——"加列"= 顶层字段 + 老文件 .get() fallback）
        "step_count": 0,         # patrol 累计的工具调用差量计数
        "cost_so_far": 0.0,      # patrol 累计的成本（USD，fail-open 解析）
        "credential_id": None,   # Task392 P0: dispatch 签发的凭据 ID（callback 校验用）
        "meta": extra or {},
    }
    save_state(state)
    return state


def save_state(state: Dict[str, Any]) -> None:
    """原子写状态文件。"""
    tid = state.get("task_id")
    if not tid:
        raise ValueError("state 缺少 task_id")
    p = task_path(tid)
    atomic_write_json(p, state)
    # 2611230963 戊：台账文件收紧到 0600（内含派单凭据号；幂等 chmod，不动内容）
    try:
        os.chmod(p, 0o600)
    except OSError as _ce:
        logger.warning("[task_state] 台账文件收紧权限失败（不阻断）: %s", _ce)


def load_state(task_id: str) -> Optional[Dict[str, Any]]:
    """读取状态文件，不存在返回 None。"""
    return safe_read_json(task_path(task_id), default=None, log_warnings=False)


def public_task_view(record: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """台账记录的对外视图（2612120000 / 2612120046）：剥凭据类字段 + 值级打码。

    背景：GET /task/<id> 与 GET /task_state 不带凭据就能调（监控与别的 Agent
    一直这么用，不能加凭据要求），改前响应里带 credential_id 的值——回调校验
    认的正是这个值，本机任何进程读一下台账接口就能冒充执行者发回调。本函数是
    这两条接口（以及 MCP 工具 check_task_status 的数据源 dispatchd.check_status）
    统一的外出关口。

    剥除规则（递归到任意深度，dict/list 都过）：
      - 键名是 credential_id：一律去掉（就算值是 None 也是凭据字段）；
      - 键名含 credential 且值是字符串、含凭据号形态（cred_+16 位小写 hex，
        形状以 credential.CRED_ID_RE 为准）：整条去掉——防以后有人往记录里
        加别的凭据类字段；
      - 名字带 credential 但值不是凭据号形态的键（说明文字之类）保留，不过度删除。
    值级打码（2612120046 补）：剩下每一个字符串值，里面凭据号形态的子串换成
    打码引用（前 8 位加省略号，复用 credential.mask_credential_ref——回调落账
    打码用的就是它，不另造写法）。盖的是 result.summary / error / warnings[] /
    checkpoint.pane_tail 这些落账时不过打码的自由文本，连同 callbacks[] 里
    11-23 之前老记录的明文一起盖住；没命中形态的文字一个字不动。
    构造新字典/新列表返回，不改传入的记录——进程内 load_state / list_active /
    list_recent 返回的仍是全量台账，巡检、回调处理、门禁插件都不受影响。
    """
    # 局部导入（同 _mask_callback_credentials 的款）：形态与打码写法单源
    from nexusos_xdr.credential import CRED_ID_RE, mask_credential_ref

    def _strip(obj):
        if isinstance(obj, dict):
            out = {}
            for k, v in obj.items():
                ks = str(k).lower()
                if ks == "credential_id":
                    continue
                if "credential" in ks and isinstance(v, str) and CRED_ID_RE.search(v):
                    continue
                out[k] = _strip(v)
            return out
        if isinstance(obj, list):
            return [_strip(v) for v in obj]
        if isinstance(obj, str):
            return mask_credential_ref(obj)
        return obj

    if record is None:
        return None
    return _strip(record)


def record_poll(task_id: str) -> None:
    # Task 2611230853 件三：patrol 每轮都会走到这里 → 顺路做被拦欠账的日汇总（轻量、内部节流）
    try:
        from nexusos_xdr.p02_hardblock import gate_debt_tick
        gate_debt_tick()
    except Exception:
        pass  # silent: 欠账告警是观测件，失败不影响轮询记录
    # Task 2611230867 件三：同一位置顺路触发停摆看门狗（2611230959 甲修正：
    # 看门狗里有 25 秒复核与子进程，只能在后台线程跑——这里只异步触发（单飞由
    # tick 内部的非阻塞锁保证）；触发失败记警告，不再静默吞掉）
    try:
        from nexusos_xdr.stall_watch import trigger_async as _stall_trigger
        _stall_trigger()
    except Exception as _se:
        logger.warning("[stall-watch] 异步触发失败（不阻断轮询记录）: %s", _se)
    """Task514: 记录主控轮询感知（poll_count + last_polled_at 持久化到单一真源）。

    GET /task/{id} 与 MCP check_task_status 查询成功时调本函数。
    把"轮询感知 done"从易失 access log 变成 task_state 持久证据。
    复用 _state_lock 防与 patrol/callback 并发写冲突。

    Args:
        task_id: 任务 ID（不存在静默返回 None——查不存在的 task 是常态）
    """
    try:
        with _state_lock(task_id):
            state = load_state(task_id)
            if state is None:
                return None
            state["poll_count"] = state.get("poll_count", 0) + 1
            state["last_polled_at"] = now_iso()
            save_state(state)
    except Exception:
        # 计数是附属动作，失败不应影响查询主业——静默吞
        pass


def get_loop_counters(task_id: str) -> Dict[str, Any]:
    """Task 297 P0-1/P0-2: 读取执行 loop 安全控制统计字段。

    向后兼容：老 state 文件（Task 297 之前创建）没有 step_count/cost_so_far 顶层字段，
    这里统一用 .get(default) 兜底，调用方无需判空。

    Returns:
        {"step_count": int, "cost_so_far": float, "step_count_source": str}
        step_count_source ∈ {"state"(顶层) / "meta"(老 fallback) / "default"}

    2612111838 第五件：巡检现在把步数写到顶层（set_loop_counters，meta 留镜像）。
    改前巡检只写 meta，所以顶层是 0 而 meta 里有数的单（上周 204 张里 120 张）
    是老路径留下的——这种单按「meta 老 fallback」读，读出来才如实。
    """
    state = load_state(task_id)
    if not state:
        return {"step_count": 0, "cost_so_far": 0.0, "step_count_source": "default"}
    if "step_count" in state:
        _top_steps = int(state.get("step_count") or 0)
        _meta_early = state.get("meta") or {}
        if _top_steps == 0 and isinstance(_meta_early, dict) and int(_meta_early.get("step_count") or 0) > 0:
            # 顶层有字段但一直是 0、meta 里有数：改前巡检只写 meta 留下的老单
            return {
                "step_count": int(_meta_early.get("step_count") or 0),
                "cost_so_far": float(_meta_early.get("cost_so_far") or 0.0),
                "step_count_source": "meta",
            }
        return {
            "step_count": _top_steps,
            "cost_so_far": float(state.get("cost_so_far") or 0.0),
            "step_count_source": "state",
        }
    # Task 295 patrol 把 step_count/cost_so_far 写到 meta 里——兼容这个路径
    meta = state.get("meta") or {}
    return {
        "step_count": int(meta.get("step_count") or 0),
        "cost_so_far": float(meta.get("cost_so_far") or 0.0),
        "step_count_source": "meta" if "step_count" in meta else "default",
    }


def _merge_counters(state: Dict[str, Any], step_count: Any, cost_so_far: Any,
                    origin: str, applied: Optional[Dict[str, bool]] = None) -> Dict[str, bool]:
    """步数与费用只增不减地并进台账（调用方持锁）：新值比台账里的大才写。

    写三处：顶层 step_count / cost_so_far（台账对外显示的字段）、meta 里的镜像、
    以及来源标记（meta.steps_origin / cost_origin：谁报的这个数——只有执行者自报的才新增，
    巡检的数被采纳时不新增、但已有的标记如实翻成 patrol）。返回哪一项真的被采纳。
    """
    done = {"steps": False, "cost": False}
    meta = dict(state.get("meta") or {})
    _new_steps = int(step_count or 0)
    if _new_steps > int(state.get("step_count") or 0):
        state["step_count"] = _new_steps
        meta["step_count"] = _new_steps
        # 来源标记：执行者自报的写明「执行者自报」；巡检的数被采纳时不新增标记
        # （免得每张单的 meta 都多出两栏），但已有的标记要如实翻成巡检——数已经是巡检的了
        if origin or "steps_origin" in meta:
            meta["steps_origin"] = origin or "patrol"
        done["steps"] = True
    _new_cost = round(float(cost_so_far or 0.0), 4)
    if _new_cost > float(state.get("cost_so_far") or 0.0):
        state["cost_so_far"] = _new_cost
        meta["cost_so_far"] = _new_cost
        if origin or "cost_origin" in meta:
            meta["cost_origin"] = origin or "patrol"
        done["cost"] = True
    # 镜像不落后于顶层（老单可能只有顶层或只有 meta 有数）
    if int(meta.get("step_count") or 0) < int(state.get("step_count") or 0):
        meta["step_count"] = state["step_count"]
    if float(meta.get("cost_so_far") or 0.0) < float(state.get("cost_so_far") or 0.0):
        meta["cost_so_far"] = state["cost_so_far"]
    state["meta"] = meta
    if applied is not None:
        applied.update(done)
    return done


def set_loop_counters(task_id: str, step_count: Any, cost_so_far: Any) -> None:
    """巡检计的步数与费用如实写进台账（锁内一次写齐；2612111838 第五件）。

    写两处：顶层 step_count / cost_so_far（台账对外显示的字段，改前一直是初始的 0），
    以及 meta 里的镜像（改前巡检写的就是 meta，老读者与既有用例还认这一份）。
    2612111843 起只增不减：执行者在完成回调里自报的数可能比巡检数的大（巡检只能
    从终端文本里数），巡检后一轮不能把它冲小。
    """
    with _state_lock(task_id):
        state = load_state(task_id)
        if state is None:
            return
        _merge_counters(state, step_count, cost_so_far, origin=None)
        save_state(state)


# === 2612111843 第四件：执行者在完成回调里自报的费用与步数 ===
# 范围上限取得很宽：真实任务离它很远，挡的是明显打错的数（比如把「分」当「美元」报进来）。
REPORTED_COST_MAX_USD = 1000.0
REPORTED_STEPS_MAX = 100000


def parse_reported_usage(body: Dict[str, Any]) -> tuple:
    """读完成回调里可选的两个字段：steps（整数）与 cost_usd（美元，小数）。

    返回 ({steps, cost_usd}——没带的是 None, 错误说明或 None)。
    类型或范围不对就报错，不悄悄丢掉；布尔值不当数字收（True 不是 1 步）。
    """
    out: Dict[str, Any] = {"steps": None, "cost_usd": None}
    if "steps" in body:
        v = body["steps"]
        if isinstance(v, bool) or not isinstance(v, int) or not (0 <= v <= REPORTED_STEPS_MAX):
            return None, f"steps 要是 0 到 {REPORTED_STEPS_MAX} 的整数，收到 {v!r}"
        out["steps"] = v
    if "cost_usd" in body:
        v = body["cost_usd"]
        if isinstance(v, bool) or not isinstance(v, (int, float)) or not (0 <= v <= REPORTED_COST_MAX_USD):
            return None, f"cost_usd 要是 0 到 {REPORTED_COST_MAX_USD} 之间的数（美元），收到 {v!r}"
        out["cost_usd"] = round(float(v), 6)
    return out, None


def merge_reported_usage(task_id: str, steps: Optional[int] = None,
                         cost_usd: Optional[float] = None, origin: str = "executor_reported") -> Dict[str, bool]:
    """把执行者自报的步数与费用并进台账：只增不减，来源标记写明是执行者自报。

    顶层与 meta 一次写齐；自报的那一次（报了多少、哪项被采纳、什么时候）记在
    meta.usage_reported 里，台账上看得出这个数的来历。
    """
    with _state_lock(task_id):
        state = load_state(task_id)
        if state is None:
            raise ValueError(f"任务 {task_id} 状态文件不存在")
        applied: Dict[str, bool] = {}
        _merge_counters(state, steps, cost_usd, origin=origin, applied=applied)
        meta = state["meta"]
        meta["usage_reported"] = {
            "steps": steps, "cost_usd": cost_usd, "at": now_iso(),
            "origin": origin, "applied": applied,
        }
        save_state(state)
        return applied


# === 2612111843 第四件：后台交卷门禁的结论 ===

def record_gate_result(task_id: str, gate_result: Optional[Dict[str, Any]], error: Optional[str] = None) -> None:
    """把后台交卷门禁的结论记进台账 meta.gate_result。

    门禁跑完才有这一条：通过没有（门禁自己出错时是 None）、被硬拦没有、哪几项没过、
    何时写的。回调客户端轮询它来定结论——门禁还在跑时字段不存在，不会被当成通过。
    """
    fails = (gate_result or {}).get("failures") or []
    with _state_lock(task_id):
        state = load_state(task_id)
        if state is None:
            return
        rec = {
            "scenario": "done",
            "at": now_iso(),
            "passed": None if (error or gate_result is None) else bool(gate_result.get("passed")),
            "error": error,
            "rejects": sorted({str(f.get("id")) for f in fails
                               if f.get("status") == "fail" and f.get("severity") == "REJECT"}),
            "warns": sorted({str(f.get("id")) for f in fails
                             if f.get("status") == "fail" and f.get("severity") != "REJECT"}),
            "hardblocked": state.get("end_reason") == "gate_blocked",
        }
        state.setdefault("meta", {})["gate_result"] = rec
        save_state(state)


def merge_task_meta(task_id: str, key: str, value: Any) -> None:
    """把 value 并进台账 meta 的一个键（锁内读改写）。两边都是字典就逐键合并，否则整体替换。"""
    with _state_lock(task_id):
        state = load_state(task_id)
        if state is None:
            return
        meta = dict(state.get("meta") or {})
        old = meta.get(key)
        if isinstance(old, dict) and isinstance(value, dict):
            meta[key] = {**old, **value}
        else:
            meta[key] = value
        state["meta"] = meta
        save_state(state)


# === 2612111843 第一件：「进入终态」钩子登记表 ===
# 照门禁引擎 register_on_pass 的样子做的一个小登记表。状态写入的必经之处是 update_status，
# 它在写完之后、锁的外面逐个调用登记的钩子——终态不管是从巡检、回调还是派单硬拦写进来的，
# 都从这里过，不用在每个调用点各加一次。
_TERMINAL_HOOKS: Dict[str, Callable] = {}


def register_terminal_hook(name: str, callback) -> None:
    """登记「进入终态」钩子（总线启动时调）。callback(state, prev_status) -> None。"""
    _TERMINAL_HOOKS[name] = callback


def clear_terminal_hooks() -> None:
    """清空钩子登记表（测试隔离用）。"""
    _TERMINAL_HOOKS.clear()


def _fire_terminal_hooks(task_id: str, state: Dict[str, Any], prev_status: str) -> None:
    """状态进终态之后（锁外）逐个调用钩子。任何异常只告警——状态已经写完落盘，
    钩子出什么问题都不能影响它；钩子没登记时什么都不做，行为与以前完全一样。"""
    for _name, _hook in list(_TERMINAL_HOOKS.items()):
        try:
            _hook(dict(state), prev_status)
        except Exception as _he:  # noqa: BLE001 — 钩子失败不能反噬状态写入
            logger.warning("[task_state] 终态钩子 %s 失败（状态已写入，不受影响）: %s",
                           _name, _he)


def migrate_legacy_state_files(dry_run: bool = False) -> Dict[str, int]:
    """Task 297 P0-1/P0-2: migration 脚本——给老 state 文件补 step_count/cost_so_far 字段。

    本体系 task_state 是 **JSON 文件存储**（非 PG 表），所以"加列 migration"=
    遍历 $NEXUS_HOME/xdr/tasks/*.json，对缺字段的文件写入默认值。

    Args:
        dry_run: True=只报告不修改
    Returns:
        {"scanned": N, "migrated": M, "skipped": K}
    """
    stats = {"scanned": 0, "migrated": 0, "skipped": 0}
    if not STATE_DIR.exists():
        return stats
    import json as _json
    for p in STATE_DIR.glob("*.json"):
        stats["scanned"] += 1
        try:
            raw = p.read_text(encoding="utf-8")
            data = _json.loads(raw)
        except Exception:
            stats["skipped"] += 1
            continue
        if "step_count" in data and "cost_so_far" in data:
            stats["skipped"] += 1
            continue
        data["step_count"] = int(data.get("step_count") or 0)
        data["cost_so_far"] = float(data.get("cost_so_far") or 0.0)
        if dry_run:
            stats["migrated"] += 1
            continue
        try:
            atomic_write_json(p, data)
            stats["migrated"] += 1
        except Exception:
            stats["skipped"] += 1
    return stats


def update_status(
    task_id: str,
    new_status: str,
    result: Optional[Dict[str, Any]] = None,
    error: Optional[str] = None,
    end_reason: Optional[str] = None,
) -> Dict[str, Any]:
    """更新任务状态（带状态机校验）。

    Args:
        task_id: 任务 ID
        new_status: 新状态（PENDING/RUNNING/DONE/FAILED/TIMEOUT/CANCELLED）
        result: DONE 时填产出（summary/files/output_path）
        error: FAILED/TIMEOUT 时填错误描述
        end_reason: S3 (Task315) 终态原因（END_REASONS 之一；仅终态写入，非法值拒绝）
    Returns:
        更新后的 state
    Raises:
        ValueError: 状态文件不存在 / 非法状态迁移 / 非法 end_reason（例外：CANCELLED→CANCELLED 幂等 no-op，不抛）
    """
    # task 275 P0-2: 持锁做 RMW，防 dispatchd 主线程 / patrol / cancel 三方竞争
    with _state_lock(task_id):
        state = load_state(task_id)
        if state is None:
            raise ValueError(f"任务 {task_id} 状态文件不存在")

        old = state["status"]
        # 任务 2612300100：CANCELLED→CANCELLED 幂等——两次取消（双击 / 并发）撞上已写的 CANCELLED 时
        # no-op 返回，不再抛（原来经 cancel 裸穿成 500）。只放 CANCELLED 这一个终态：DONE/FAILED/TIMEOUT 的
        # 同值写入照旧抛——handler/patrol/dispatch 三处靠这个 ValueError 识别「回调已先到」，走迟到合并或
        # 跳过通知（任务 2612300100 不要做：三处容忍语义不动）。
        if old == "CANCELLED" and new_status == "CANCELLED":
            return state

        # 终态不可迁移——1401-d2 唯一例外：TIMEOUT→DONE 单向矫正
        # （迟到 done 到达时 status 修正为 DONE，51% 误报根治）；
        # 2612111838 第三件：再加一个同方向的例外 FAILED→DONE（判失败后交卷确实到达）。
        # 这两类改回 DONE 只认 update_status 的调用方（回调入口）自己把关凭据：
        # 迁移表只管「状态机允许」，谁触发改回 DONE 由 handler 决定。
        _is_reopen = (old == "TIMEOUT" and new_status == "DONE") or \
                     (old == "FAILED" and new_status == "DONE")
        if old in TERMINAL_STATES and not _is_reopen:
            raise ValueError(f"任务 {task_id} 已是终态 {old}，不能迁移到 {new_status}")

        # 校验迁移合法性
        allowed = VALID_TRANSITIONS.get(old, set())
        if new_status not in allowed:
            raise ValueError(f"非法状态迁移: {old} → {new_status} (允许: {allowed})")

        state["status"] = new_status

        # 1401-d2: TIMEOUT→DONE 矫正时强制 end_reason=done_after_timeout
        # （覆盖调用方传的 "completed"——可观测性：消费方能区分正常完成 vs 迟到矫正）
        if old == "TIMEOUT" and new_status == "DONE":
            end_reason = "done_after_timeout"
        # 2612111838 第三件: FAILED→DONE 矫正时强制 end_reason=done_after_failure，
        # 并照记 done_late（原终态记在 done_late_from_status）——消费方能看出
        # 「这张单先被判过失败、后来交卷到达才改回 DONE」。
        if old == "FAILED" and new_status == "DONE":
            end_reason = "done_after_failure"
            state["done_late"] = True
            state["done_late_ts"] = now_iso()
            state["done_late_from_status"] = "FAILED"

        # Task594: 终态默认映射兜底（漏宝#34）——调用方漏传 reason 不再存 None。
        # 值对齐 15 调用方主流传参（grep 统计见 Task594 report）：DONE→completed /
        # FAILED→error / TIMEOUT→timeout / CANCELLED→aborted（注意 "cancelled"
        # 不在 END_REASONS 枚举，CANCELLED 现有传参是 aborted）。
        # 显式传参优先不变；is None 判空（非 or——空串语义另行校验拦截）。
        if end_reason is None and new_status in TERMINAL_STATES:
            end_reason = _DEFAULT_END_REASONS.get(new_status)

        # S3 (Task315): 终态原因——终态时写入（未传参保留原值），非终态忽略
        if end_reason is not None:
            if end_reason not in END_REASONS:
                raise ValueError(f"非法 end_reason: {end_reason}（合法: {sorted(END_REASONS)}）")
            if new_status in TERMINAL_STATES:
                state["end_reason"] = end_reason

        # 时间戳维护
        if new_status == "RUNNING" and state.get("started") is None:
            state["started"] = now_iso()
        if new_status in TERMINAL_STATES:
            state["finished"] = now_iso()
            # 计算 duration
            if state.get("started"):
                try:
                    import datetime as _dt
                    s = _dt.datetime.fromisoformat(state["started"])
                    f = _dt.datetime.fromisoformat(state["finished"])
                    # 加固: 归一化 tz(naive 补 UTC),防 started/finished 混用致 TypeError
                    if s.tzinfo is None: s = s.replace(tzinfo=_dt.timezone.utc)
                    if f.tzinfo is None: f = f.replace(tzinfo=_dt.timezone.utc)
                    state["duration_sec"] = round((f - s).total_seconds(), 1)
                except Exception:
                    pass

        if result is not None:
            state["result"] = result
        if error is not None:
            state["error"] = error

        save_state(state)
        _snap, _prev = dict(state), old

    # 2612111843 第一件：进终态后在锁外触发钩子（给主控的推送等）。「进终态」= 新状态
    # 是终态且与原状态不同：第一次进任一终态算；判失败或超时之后因交卷迁回 DONE 又是
    # 一次；重复交卷、迟到合并不改状态，不算。必须在锁外——钩子会回头写台账，
    # 在锁内调会和自己抢同一把锁。钩子里的异常在触发处吞成告警。
    if new_status in TERMINAL_STATES and _prev != new_status:
        _fire_terminal_hooks(task_id, _snap, _prev)
    return state


def merge_late_result(
    task_id: str,
    result: Optional[Dict[str, Any]] = None,
    error: Optional[str] = None,
) -> Dict[str, Any]:
    """Task576 例③: 终态后迟到的真 done 合并（不走迁移，不破坏终态语义）。

    背景（Task562 实锤）: TIMEOUT 终态化后小弟真 done 到达，update_status 抛
    ValueError 被 callback 吞成 WARNING——DONE 事实只进 callbacks[]，轮询方
    （wait_callback / GET /task）永远看不到 result。

    本函数是"合并"路径（571 底稿裁决，非"迁移"）:
    - status 不变（TERMINAL_STATES 不可迁移的约束保持）
    - result 合并写入（原 None → 填充真产出）
    - end_reason: timeout → done_after_timeout（其余终态保留原值，只设标志）
    - done_late=True 顶层标志（callbacks[] 之外的感知通道）

    Args:
        task_id: 任务 ID
        result: 迟到的 done 产出（summary/files 等）
        error: 可选错误信息
    Returns:
        合并后的 state
    Raises:
        ValueError: 任务不存在 / 非终态（应走 update_status）/ 已合并过（幂等拒绝）
    """
    with _state_lock(task_id):
        state = load_state(task_id)
        if state is None:
            raise ValueError(f"任务 {task_id} 状态文件不存在")
        old = state["status"]
        if old not in TERMINAL_STATES:
            raise ValueError(
                f"任务 {task_id} 非终态 {old}，迟到合并仅适用于终态（常规更新走 update_status）"
            )
        if state.get("done_late"):
            raise ValueError(f"任务 {task_id} 已合并过迟到结果（幂等拒绝）")
        if result is not None:
            if old == "DONE" and isinstance(state.get("result"), dict):
                # T1556 B8: 重复 done（curl/客户端超时重试）非迟到——原整体覆盖
                # 在第二次 body 不全时丢第一次的 files/experiences。改字段级合并：
                # 旧值优先（第一次 done 是权威产出），新值只补空缺；files 取并集
                # 去重保序。duplicate_done 区分重复与真迟到（去 done_late 语义污染）。
                _old_r = state["result"]
                _merged_r = dict(result)
                for _k, _v in _old_r.items():
                    if _v is not None and _v != "" and _v != [] and _v != {}:
                        _merged_r[_k] = _v
                _seen_files = set()
                _merged_r["files"] = [
                    _f for _f in (list(_old_r.get("files") or []) + list(_merged_r.get("files") or []))
                    if not (_f in _seen_files or _seen_files.add(_f))
                ]
                state["result"] = _merged_r
                state["duplicate_done"] = True
            else:
                state["result"] = result
        if error is not None:
            state["error"] = error
        if state.get("end_reason") == "timeout":
            state["end_reason"] = "done_after_timeout"
        state["done_late"] = True
        state["done_late_ts"] = now_iso()
        state["done_late_from_status"] = old
        save_state(state)
        return state


def update_field(task_id: str, field: str, value: Any) -> None:
    """更新单个字段（不改 status，不走状态机校验）。

    Task 280 P1-19: 替代 dispatchd 里直接改 state dict 绕过状态机的写法。
    只用于改 notify_url / dispatched_path 等非状态字段——
    改 status 必须走 update_status（有 VALID_TRANSITIONS 校验）。
    """
    with _state_lock(task_id):
        state = load_state(task_id)
        if state is None:
            raise ValueError(f"任务不存在: {task_id}")
        state[field] = value
        save_state(state)


class CallbackLimitError(Exception):
    """T1556 B3: callbacks[] 上限锁内复核触发（治 check-then-append 并发击穿）。"""


def append_callback(
    task_id: str,
    callback: Dict[str, Any],
    max_callbacks: Optional[int] = None,
) -> None:
    """记录收到的 /report 回调。

    T1556 B3: max_callbacks 提供时在锁内原子复核（读长→判定→append 单临界区），
    封死调用方旧快照判定与 append 之间的并发击穿窗口（两并发同读 199 双过→201）。
    超限抛 CallbackLimitError，由调用方转 429。
    """
    # task 275 P0-2: 持锁 RMW
    with _state_lock(task_id):
        state = load_state(task_id)
        if state is None:
            return
        if (
            max_callbacks is not None
            and len(state.get("callbacks") or []) >= max_callbacks
        ):
            raise CallbackLimitError(
                f"callbacks 已达上限 {max_callbacks}（锁内复核，T1556 B3）"
            )
        state.setdefault("callbacks", []).append(
            # 2611230963 戊：回调正文落台账前打码凭据号（形状以 credential 签发函数为准）；
            # 派单凭据 credential_id 字段是回调校验要读的，不打
            {"ts": now_iso(), **_mask_callback_credentials(callback)}
        )
        save_state(state)


def _mask_callback_credentials(callback: Dict[str, Any]) -> Dict[str, Any]:
    """回调体里凭据号打码；credential_id 字段保持完整（回调校验要读）。"""
    from nexusos_xdr.credential import _mask_obj
    keep = callback.get("credential_id")
    masked = _mask_obj(callback)
    if keep is not None and "credential_id" in callback:
        masked["credential_id"] = callback["credential_id"]
    return masked


def append_warning(task_id: str, warning: str) -> None:
    """追加 guards 警告等。"""
    # task 275 P0-2: 持锁 RMW
    with _state_lock(task_id):
        state = load_state(task_id)
        if state is None:
            return
        state.setdefault("warnings", []).append(warning)
        save_state(state)


def once_flag(task_id: str, key: str) -> bool:
    """T657 修1: 幂等一次性标记——同 key 只返回 True 一次。

    治 648 实证的 bg-gate 重扫放大：同任务同结果重复发 gate 事件/警告
    （同秒爆发 38 条，唯一任务仅 17-18 个）。调用方首次拿到 True 执行动作，
    之后 False 跳过。结果变化用不同 key 表达（如 fail→pass 是新 key 自然重发）。
    无状态文件（合成测试/极老任务）保守放行 True——宁可重复不可丢信号。
    """
    with _state_lock(task_id):
        state = load_state(task_id)
        if state is None:
            return True
        flags = state.setdefault("once_flags", {})
        if flags.get(key):
            return False
        flags[key] = now_iso()
        save_state(state)
        return True


def enforce_gate_block(task_id: str, reject_items: list) -> Dict[str, Any]:
    """P0-2 (Task 2611111759): REJECT 硬拦——已 DONE completed 任务 end_reason 翻 gate_blocked。

    背景：Task492 为防 callback 热路径死锁把 gate 降为「记 warning 不阻断」，
    1750 实测 20 单 15 单带 REJECT 警告仍 completed（75% 放行）。三前置满足后
    在后台 gate 线程里翻（零热路径竞争，死锁红线不变）。
    锁内 RMW；幂等（已 gate_blocked 直接返回，不覆盖首次快照元数据）；只收
    已 DONE 任务——patrol 拦截路径（不标 DONE 继续等真回调）语义不变（Task476）。
    reject_items: [{id, severity, detail}, ...]（调用方从 gate failures 提取）。
    """
    with _state_lock(task_id):
        state = load_state(task_id)
        if state is None:
            raise ValueError(f"任务 {task_id} 状态文件不存在")
        if state.get("end_reason") == "gate_blocked":
            return state  # 幂等：复核重扫不覆盖首次 blocked 元数据
        if state.get("status") != "DONE":
            raise ValueError(
                f"任务 {task_id} status={state.get('status')} 非 DONE——硬拦翻转只适用于 DONE 终态")
        _codes = sorted({str(r.get("id")) for r in reject_items or [] if r.get("id")})
        state["end_reason"] = "gate_blocked"
        state["gate_block"] = {
            "blocked_at": now_iso(),
            "rejects": reject_items or [],
        }
        state.setdefault("warnings", []).append(
            f"gate_blocked: REJECT 硬拦生效（{','.join(_codes) or '?'}）——待 owner 认领/复核")
        save_state(state)
        return state


def clear_gate_block(task_id: str, detail: str = "") -> Optional[Dict[str, Any]]:
    """P0-① (Task 2611111774): 复核出路——blocked 单重发 done 且 gate PASS 时清账。

    1770 P0① 实证出路断头：enforce_gate_block 幂等只防重复翻转，无 blocked→
    completed 回路——owner 修复产出后重发 done，merge_late_result 保留原
    end_reason（duplicate_done 分支），任务永久滞留 gate_blocked。本函数在
    bg-gate PASS 分支调用：end_reason==gate_blocked → 清回 completed +
    gate_block.cleared_at/cleared_evidence 留痕 + warning（历史归因三要素）。
    非 blocked 单返回 None（首次 done 的 PASS 走此路径=零开销 no-op）。
    锁内 RMW（与 enforce 同款）；幂等：重复 PASS 时 end_reason 已非
    gate_blocked → 自然 no-op，不重复写留痕。池行闭环由调用方（p02）接续。
    """
    with _state_lock(task_id):
        state = load_state(task_id)
        if state is None:
            return None
        if state.get("end_reason") != "gate_blocked":
            return None
        state["end_reason"] = "completed"
        gb = dict(state.get("gate_block") or {})
        gb["cleared_at"] = now_iso()
        gb["cleared_evidence"] = (detail or "done 重发后 gate PASS")[:200]
        state["gate_block"] = gb
        # 生命周期对称（P0-② 续，Task 2611111774）：清账恢复「可再拦」——
        # once_flag p02_hardblocked 同源清除（同锁内直改 once_flags，禁调
        # once_flag 本体=非重入死锁）。否则清账后再次 REJECT 被幂等门挡死，
        # 出路反而变成单程票（清账一次后永不能再拦）。
        state.setdefault("once_flags", {}).pop("p02_hardblocked", None)
        state.setdefault("warnings", []).append(
            "gate_blocked 清账: 复核出路走通（重发 done 且 gate PASS）——end_reason 回 completed")
        save_state(state)
        return state


def save_checkpoint(task_id: str, pane_text: str) -> None:
    """cancel 前保存 tmux pane 快照（用于事后审查）。"""
    # task 275 P0-2: 持锁 RMW
    with _state_lock(task_id):
        state = load_state(task_id)
        if state is None:
            return
        state["checkpoint"] = {
            "ts": now_iso(),
            "pane_tail": pane_text[-2000:] if pane_text else "",  # 截尾 2000 字符
        }
        save_state(state)


def list_active() -> List[Dict[str, Any]]:
    """列出所有非终态任务（RUNNING/PENDING）。"""
    ensure_dir()
    active = []
    for p in STATE_DIR.glob("*.json"):
        state = safe_read_json(p, default=None, log_warnings=False)
        if state and state.get("status") not in TERMINAL_STATES:
            active.append(state)
    return active


def list_recent(limit: int = 20) -> List[Dict[str, Any]]:
    """列出最近的任务（按修改时间倒序）。"""
    ensure_dir()
    files = sorted(STATE_DIR.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    out = []
    for p in files[:limit]:
        state = safe_read_json(p, default=None, log_warnings=False)
        if state:
            out.append(state)
    return out

def list_unacked(hours: float = 24.0) -> List[Dict[str, Any]]:
    """列出窗口内 DONE 且未 ack 的任务（Task 1384 done 总结强制消费）。

    ack 语义：主控复述小弟总结 key_points 后 POST /task/{id}/ack 回写
    acked=true。窗口（默认 24h）外的历史任务自然豁免——机制上线无需回填。
    消费方：dispatch gate D9（REJECT 拦派单）+ persist gate P17（WARN 提醒）。
    """
    from datetime import datetime, timedelta, timezone  # 局部导入：仅本函数用

    ensure_dir()
    cutoff = datetime.now(timezone.utc) - timedelta(hours=hours)
    out: List[Dict[str, Any]] = []
    for p in STATE_DIR.glob("*.json"):
        state = safe_read_json(p, default=None, log_warnings=False)
        if not state or state.get("status") != "DONE" or state.get("acked"):
            continue
        fin = str(state.get("finished") or "")
        try:
            ft = datetime.fromisoformat(fin.replace("Z", "+00:00"))
            if ft.tzinfo is None:
                ft = ft.replace(tzinfo=timezone.utc)
        except ValueError:
            continue  # finished 缺失/无效：不计入（保守不拦）
        if ft >= cutoff:
            out.append(state)
    out.sort(key=lambda s: str(s.get("finished") or ""), reverse=True)
    return out


def ack_hold(state: Optional[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    """2612111838 第四件：这张单现在能不能签收——被门禁硬拦且没清账的，返回拦签的理由。

    「被拦且没清账」只看一个事实：结束原因还是 gate_blocked（清账回路 clear_gate_block
    走通后会把它改回 completed，那时自然放行）。返回的字典直接并进签收接口的响应：
    被哪几项拦了、什么时候拦的、怎样清账。没被拦返回 None。
    """
    if not state or state.get("end_reason") != "gate_blocked":
        return None
    gb = state.get("gate_block") or {}
    return {
        "reason": "gate_blocked",
        "blocked_at": gb.get("blocked_at"),
        "rejects": [
            {"id": r.get("id"), "detail": str(r.get("detail") or "")[:200]}
            for r in (gb.get("rejects") or [])
        ],
        "how_to_clear": (
            "按任务目录 output/gate-block-snapshot.json 里的 rejects 修好产出，"
            "用统一回调命令重发 done（带派单凭据）；后台门禁通过即清账"
            "（结束原因回到 completed），再来签收"
        ),
    }


def list_unacked_gate_blocked(hours: float = 24.0) -> List[Dict[str, Any]]:
    """2612111838 第四件：未签收完成单里「被硬拦、还没清账」的那几张。

    成员是 list_unacked 的子集——被拦的单仍留在未签收清单里（派单门禁 D9 只消费
    那份清单，整体拿掉会改变 D9 的语义）；这里只是单独挑出来，让主控一眼看到
    哪几张现在签不了、要先清账。
    """
    return [s for s in list_unacked(hours=hours) if ack_hold(s) is not None]


def is_terminal(task_id: str) -> bool:
    """任务是否已终态。"""
    s = load_state(task_id)
    return s is not None and s.get("status") in TERMINAL_STATES


# === 自测 ===
def _self_test() -> None:
    print("=== task_state.py 自测 ===")
    import tempfile
    # 临时切 STATE_DIR
    global STATE_DIR
    orig = STATE_DIR
    STATE_DIR = Path(tempfile.mkdtemp())
    try:
        # 1. create
        s = create_task("test-1", "agent-a", "agent-b", "/tmp/task.md", timeout=60)
        assert s["status"] == "PENDING"
        print("  ✓ create_task → PENDING")

        # 2. PENDING → RUNNING
        s = update_status("test-1", "RUNNING")
        assert s["status"] == "RUNNING"
        assert s["started"] is not None
        print("  ✓ PENDING → RUNNING (started 记录)")

        # 3. 非法迁移（PENDING 不能直接到 DONE——DONE 必须经过 RUNNING）
        s2 = create_task("test-2", "agent-a", "agent-c", "/tmp/t.md")
        try:
            update_status("test-2", "DONE")
            print("  ✗ FAIL: 非法迁移没拦住")
            raise SystemExit(1)
        except ValueError:
            print("  ✓ 非法迁移 PENDING→DONE 被拦")

        # 3b. P1-5: PENDING → FAILED 合法（dispatchd 异常路径）
        s4 = create_task("test-4", "agent-a", "agent-d", "/tmp/t.md")
        s4 = update_status("test-4", "FAILED", error="ensure_no_popup 抛异常")
        assert s4["status"] == "FAILED"
        assert s4["error"] == "ensure_no_popup 抛异常"
        print("  ✓ PENDING → FAILED 合法（P1-5）")

        # 3c. P2-4: 非法 task_id（路径遍历）
        try:
            task_path("../../tmp/evil")
            print("  ✗ FAIL: 路径遍历没拦住")
            raise SystemExit(1)
        except ValueError:
            print("  ✓ 非法 task_id 被拦（P2-4）")

        # 4. RUNNING → DONE + duration
        s = update_status("test-1", "DONE", result={"summary": "ok"})
        assert s["status"] == "DONE"
        assert s["result"] == {"summary": "ok"}
        assert s["finished"] is not None
        assert s["duration_sec"] is not None
        print(f"  ✓ RUNNING → DONE (duration={s['duration_sec']}s)")

        # 5. 终态不可迁移
        try:
            update_status("test-1", "RUNNING")
            print("  ✗ FAIL: 终态迁移没拦住")
            raise SystemExit(1)
        except ValueError:
            print("  ✓ 终态 DONE→RUNNING 被拦")

        # 6. checkpoint + callback
        s3 = create_task("test-3", "agent-a", "agent-d", "/tmp/t.md")
        update_status("test-3", "RUNNING")
        save_checkpoint("test-3", "pane text here")
        append_callback("test-3", {"status": "progress", "msg": "step1"})
        append_warning("test-3", "[WARN] > 覆盖")
        s3 = load_state("test-3")
        assert s3["checkpoint"]["pane_tail"] == "pane text here"
        assert len(s3["callbacks"]) == 1
        assert len(s3["warnings"]) == 1
        print("  ✓ checkpoint + callback + warning")

        # 7. list_active（test-2 PENDING + test-3 RUNNING = 2 个活跃）
        active = list_active()
        assert len(active) == 2, f"期望 2 个活跃，实际 {len(active)}"
        print(f"  ✓ list_active → {len(active)} 个活跃任务")

        print("\n结果: 全部通过")
    finally:
        import shutil
        shutil.rmtree(STATE_DIR, ignore_errors=True)
        STATE_DIR = orig


if __name__ == "__main__":
    _self_test()
