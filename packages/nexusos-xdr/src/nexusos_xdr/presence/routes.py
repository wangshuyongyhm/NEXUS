from nexusos_xdr.proc_origin import wrap as _origin_wrap
#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""nexusos_xdr.presence.routes — NEXUS-PRESENCE HTTP 路由域（Task604 #57 批次③子包化试点）。

从 mcp_server.py 物理迁入（行为零变化——函数体原样搬家，只整容器不整形容）：
    /session/register /unregister /heartbeat /active /event /events /host-session
    /broadcast /op-log(POST+GET)

架构（试点模式，后续批次复用）：
    - 显式注册：本模块暴露 register_routes(mcp)，由 mcp_server 启动处调用一次。
      装饰器（@mcp.custom_route）在 register_routes 内执行——注册时机显式可见，
      禁止靠 import 副作用注册（顺序敏感=路由丢失风险）。
    - 依赖方向：mcp_server → presence 单向。本模块禁止 import mcp_server。
    - 交叉依赖注入：_issue_search_cred 是 mcp_server 域的凭据签发辅助（非
      presence 域），通过 register_routes(mcp, issue_search_cred=...) 注入——
      避免子包反向 import。
"""
import logging
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor, wait as _wait_futures
from pathlib import Path
from typing import Any, Callable, Dict, Optional, Set, Tuple

import anyio
from starlette.requests import Request
from starlette.responses import JSONResponse

from nexusos_xdr import session_state
from nexusos_xdr._vault_env import VAULT_ROOT

logger = logging.getLogger("nexusos-xdr.presence")

# === 2611192130 J1: heartbeat 落流聚合缓存（策略见 http_session_heartbeat docstring）===
_HB_LAST_EVENT: Dict[str, tuple] = {}          # agent → ((status, task), monotonic_ts)
_HB_MIN_INTERVAL_SEC = 300.0                   # 无变化保底跳间隔：每 agent 日 ≤288 条

# === 任务 2612121018：在线会话静态检索凭据定期续签 ===
# 阈值按 CRED_TTL_HOURS（24h）半衰期（50% = 12h）推导，留足 12 小时重试余量；
# 仅通过本地 os.stat 预检，文件新鲜时零 DB 查询；真正续签投递到后台线程池，
# 不占心跳同步路径，且按 agent 做 single-flight 防并发双签 + 失败 60s 冷却。
_RENEW_AFTER_RATIO = 0.5
_RENEW_DEFAULT_TTL_HOURS = 24
_RENEW_RETRY_COOLDOWN_SEC = 60.0
_RENEW_EXECUTOR = ThreadPoolExecutor(max_workers=2, thread_name_prefix="search-cred-renew")
_RENEW_LOCK = threading.Lock()
_RENEW_INFLIGHT: Set[str] = set()
_RENEW_FAIL_AT: Dict[str, float] = {}
_RENEW_FUTURES: Set[Any] = set()

# 注入位（register_routes 时绑定；Task639 T3: 参数已改必传——漏传在启动期
# TypeError fail-fast，而非运行期静默跳过签发。值仍可为 None——register 端点
# 内 None 守卫（Task639 新③）护显式传 None 场景）
_issue_search_cred: Optional[Callable[[str, str], Optional[str]]] = None


def _resolve_vault_root() -> Path:
    env_vr = os.environ.get("NEXUS_VAULT_ROOT", "").strip()
    return Path(env_vr) if env_vr else VAULT_ROOT


def _static_search_file(agent: str) -> Path:
    return _resolve_vault_root() / "05-System" / "Agent" / agent / "search_cred.txt"


def _renew_after_seconds() -> float:
    raw = os.environ.get("NEXUS_SEARCH_CRED_RENEW_SEC", "").strip()
    if raw:
        try:
            val = float(raw)
            if val > 0:
                return val
        except ValueError:
            logger.warning("[2612121018] NEXUS_SEARCH_CRED_RENEW_SEC=%r 非法，回退默认半衰期", raw)
    ttl_hours = _RENEW_DEFAULT_TTL_HOURS
    try:
        from nexusos_xdr.credential import CRED_TTL_HOURS
        if float(CRED_TTL_HOURS) > 0:
            ttl_hours = float(CRED_TTL_HOURS)
    except Exception as _e:
        logger.warning("[2612121018] 读取 CRED_TTL_HOURS 失败，回退 24h: %s", type(_e).__name__)
    return ttl_hours * 3600.0 * _RENEW_AFTER_RATIO


def _check_machine_identity(agent: str) -> Tuple[bool, bool]:
    """返回 (is_machine, import_failed)。机器名单来源与登记/签发同源。"""
    try:
        from nexusos_mem.apply_honesty import MACHINE_AGENTS as _MA
        return (agent.strip().lower() in {n.strip().lower() for n in _MA}), False
    except Exception as _e:
        logger.warning("[2611230886] 机器名单导入失败 (agent=%s, err=%s: %s)", agent, type(_e).__name__, _e)
        return False, True


def _renewal_reason(agent: str, now_ts: Optional[float] = None) -> Optional[str]:
    """纯本地 stat 预检：需要续签返回原因（missing/empty/aged），新鲜返回 None。"""
    sf = _static_search_file(agent)
    try:
        st = sf.stat()
    except FileNotFoundError:
        return "missing"
    except OSError as _e:
        logger.warning("[2612121018] 静态检索凭据文件 stat 失败 (agent=%s): %s", agent, type(_e).__name__)
        return None
    if st.st_size == 0:
        return "empty"
    now = time.time() if now_ts is None else now_ts
    if (now - st.st_mtime) >= _renew_after_seconds():
        return "aged"
    return None


def _mask_err(exc: Exception) -> str:
    try:
        from nexusos_xdr.credential import mask_credential_ref
        return mask_credential_ref(f"{type(exc).__name__}: {exc}")
    except Exception:  # silent: 打码辅助不可用时仅输出异常类名，防止带出原文
        return type(exc).__name__


def _run_search_renewal(
    agent: str,
    role: str,
    reason: str,
    issue_fn: Callable[[str, str], Optional[str]],
) -> bool:
    """后台线程池执行续签：沿用机器名单拦截 + 复用既有签发辅助 + 记日志与事件（无凭据值）。"""
    try:
        is_machine, import_failed = _check_machine_identity(agent)
        if is_machine:
            logger.debug("[2612121018] 机器名单内身份 %s 跳过静态检索凭据续签", agent)
            return False
        if import_failed:
            logger.warning("[2612121018] 机器名单导入失败，身份 %s 拒绝续签静态检索凭据（fail-closed）", agent)
            with _RENEW_LOCK:
                _RENEW_FAIL_AT[agent] = time.monotonic()
            return False
        cur_reason = _renewal_reason(agent)
        if cur_reason is None:
            return False
        issued = issue_fn(agent, role)
        if not issued:
            logger.warning("[2612121018] 静态检索凭据续签未签出（不影响心跳）: agent=%s role=%s reason=%s", agent, role, cur_reason)
            with _RENEW_LOCK:
                _RENEW_FAIL_AT[agent] = time.monotonic()
            return False
        renewed_at = session_state.now_iso()
        with _RENEW_LOCK:
            _RENEW_FAIL_AT.pop(agent, None)
        logger.info("[2612121018] 静态检索凭据已续签: agent=%s role=%s at=%s reason=%s", agent, role, renewed_at, cur_reason)
        session_state.emit_system_event(
            agent,
            "search_cred_renewed",
            detail=f"静态检索凭据已续签: agent={agent} at={renewed_at} reason={cur_reason}",
            extra={"renewed_at": renewed_at, "reason": cur_reason},
            dedup=False,
        )
        return True
    except Exception as _e:
        logger.warning("[2612121018] 静态检索凭据续签异常（不影响心跳）: agent=%s err=%s", agent, _mask_err(_e))
        with _RENEW_LOCK:
            _RENEW_FAIL_AT[agent] = time.monotonic()
        return False
    finally:
        with _RENEW_LOCK:
            _RENEW_INFLIGHT.discard(agent)


def maybe_schedule_search_renewal(
    agent: str,
    role: str = "executor",
    status: str = "working",
    issue_fn: Optional[Callable[[str, str], Optional[str]]] = None,
):
    """心跳异步续签入口（非阻塞）：文件新鲜直接返回 None；需续签时投递到后台线程池。"""
    try:
        if not agent or str(status or "").strip().lower() == "offline":
            return None
        fn = issue_fn if issue_fn is not None else _issue_search_cred
        if fn is None:
            logger.warning("[2612121018] _issue_search_cred 未注入，跳过续签 (agent=%s)", agent)
            return None
        reason = _renewal_reason(agent)
        if reason is None:
            return None
        now_mono = time.monotonic()
        with _RENEW_LOCK:
            if agent in _RENEW_INFLIGHT:
                return None
            last_fail = _RENEW_FAIL_AT.get(agent)
            if last_fail is not None and (now_mono - last_fail) < _RENEW_RETRY_COOLDOWN_SEC:
                return None
            _RENEW_INFLIGHT.add(agent)
        try:
            fut = _RENEW_EXECUTOR.submit(_run_search_renewal, agent, role or "executor", reason, fn)
        except Exception as _se:
            with _RENEW_LOCK:
                _RENEW_INFLIGHT.discard(agent)
            logger.warning("[2612121018] 提交续签线程池任务失败（不影响心跳）: agent=%s err=%s", agent, _mask_err(_se))
            return None
        with _RENEW_LOCK:
            _RENEW_FUTURES.add(fut)
        fut.add_done_callback(lambda _f: _discard_renewal_future(_f))
        return fut
    except Exception as _e:
        logger.warning("[2612121018] 心跳续签调度异常（不影响心跳）: agent=%s err=%s", agent, _mask_err(_e))
        return None


def _discard_renewal_future(fut) -> None:
    with _RENEW_LOCK:
        _RENEW_FUTURES.discard(fut)


def wait_pending_renewals(timeout: float = 5.0) -> None:
    """等待当前已提交的续签任务结束（单测用，零 sleep）。"""
    with _RENEW_LOCK:
        pending = list(_RENEW_FUTURES)
    if pending:
        _wait_futures(pending, timeout=timeout)


def _reset_renewal_state_for_tests() -> None:
    with _RENEW_LOCK:
        _RENEW_INFLIGHT.clear()
        _RENEW_FAIL_AT.clear()
        _RENEW_FUTURES.clear()


def register_routes(mcp: Any, issue_search_cred: Callable[[str, str], Optional[str]]) -> None:
    """在 mcp 实例上显式注册 presence 域全部 HTTP 路由（10 函数 11 路由）。

    跨模块契约:
        mcp_server 启动处（模块加载尾部）调用一次，且必须在 mcp 启动监听前——
        FastMCP 装饰注册需发生在 uvicorn run 之前。

    并发语义:
        仅注册期执行（进程启动单线程阶段）；注册后路由函数的并发语义与
        迁移前完全一致（anyio.to_thread 桥接 session_state 同步调用）。

    幂等性:
        🔴 非幂等——重复调用会对同 path 二次注册（FastMCP 行为=路由表重复项）。
        调用方（mcp_server）保证只调一次。

    Args:
        mcp: FastMCP 实例（宿主）
        issue_search_cred: 凭据签发辅助（mcp_server 域注入，register 端点用）
    """
    global _issue_search_cred
    _issue_search_cred = issue_search_cred

    mcp.custom_route("/session/register", methods=["POST"])(
        _origin_wrap(http_session_register, "register", 19998))
    mcp.custom_route("/session/unregister", methods=["POST"])(
        _origin_wrap(http_session_unregister, "unregister", 19998))
    mcp.custom_route("/session/heartbeat", methods=["POST"])(
        _origin_wrap(http_session_heartbeat, "heartbeat", 19998))
    mcp.custom_route("/session/host-session", methods=["POST"])(
        _origin_wrap(http_session_host_session, "host-session", 19998))
    mcp.custom_route("/session/active", methods=["GET"])(http_session_active)
    mcp.custom_route("/session/event", methods=["POST"])(
        _origin_wrap(http_session_event, "session_event", 19998))
    mcp.custom_route("/session/events", methods=["GET"])(http_session_events)
    mcp.custom_route("/session/broadcast", methods=["POST"])(
        _origin_wrap(http_session_broadcast, "broadcast", 19998))
    mcp.custom_route("/session/op-log", methods=["POST"])(
        _origin_wrap(http_session_op_log, "op_log", 19998))
    mcp.custom_route("/session/op-log", methods=["GET"])(http_session_op_log_query)




async def http_session_register(request: Request) -> JSONResponse:
    """Agent 注册到在场景（init 时调用）。

    Body: {"agent":"zcode","role":"orchestrator","session_id":"...","current_task":"...","status":"init"}
    """
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "无效 JSON"}, status_code=400)
    agent = body.get("agent", "")
    if not agent:
        return JSONResponse({"error": "缺少 agent"}, status_code=400)
    def _register_sync():
        sessions = session_state.register_agent(
            agent=agent,
            role=body.get("role", "executor"),
            session_id=body.get("session_id", ""),
            current_task=body.get("current_task", ""),
            status=body.get("status", "init"),
            host_session=body.get("host_session", ""),
        )
        # Task543: reg_kind=router 的重注册写专用 type（与 MCP 入口一致，观测器不误报）
        _evt_type_543 = "router_register" if body.get("reg_kind") == "router" else "init"
        # 1636 活④: 事件透传 session_id（extra 顶层合并）——e2esuite-* 等结构性豁免
        # 靠它识别（check_gate_grace 读 evt.session_id），此前只进 sessions 表不落事件流
        session_state.append_event(agent, _evt_type_543, detail=f"注册: role={body.get('role','executor')}, task={body.get('current_task','')}",
                                   extra={"session_id": body.get("session_id", "")})
        init_context = {}
        try:
            from nexusos_xdr.exp_injector import inject_for_init
            init_context = inject_for_init(agent, role=body.get("role", "executor"))
        except Exception as _ie:
            logger.debug(f"[exp_injector] init 注入失败（不阻塞 register）: {_ie}")
        # Task639 新③: 未注入时守卫（:29 注释声称 None 时跳过签发，原直调 TypeError→500）
        # 2611230886：机器名单内的名字不签发检索凭据（防两步绕过「不记套用」）
        _machine_hit = False
        _machine_import_failed = False
        try:
            from nexusos_mem.apply_honesty import MACHINE_AGENTS as _MA
            _machine_hit = agent.strip().lower() in {n.strip().lower() for n in _MA}
        except Exception as _e:
            _machine_hit = False
            _machine_import_failed = True
            # 主控审阅补（2611230886）：导入失败不静默放行——记警告（身份+原因+照常签发）
            logger.warning(f"[2611230886] 机器名单导入失败，身份 {agent} 无法判定，照常签发 search_cred（原因: {type(_e).__name__}: {_e}）")
        if _machine_hit:
            _search_cred = None
            logger.info(f"[2611230886] 机器名单内身份 {agent} 登记不签发 search_cred（防绕过不记套用）")
        elif _issue_search_cred is not None:
            _search_cred = _issue_search_cred(agent, body.get("role", "executor"))
        else:
            _search_cred = None
            logger.warning("[presence] _issue_search_cred 未注入，register 跳过 search_cred 签发")
        # 任务 2612300140 · G12：记录里已有宿主会话号（PreToolUse 钩子刷的）就顺手登记进 ZCode 会话映射表——批重启后
        # SessionStart 钩子没重跑的窗口靠这一下补上「未绑映射」；没有就不动（钩子刷到那一拍，set_host_session 也会登）
        _host = str((sessions.get(agent) or {}).get("host_session") or "").strip()
        _map_note = session_state.auto_map_host_session(agent, _host) if _host else "skipped:no-host-session"
        return sessions, init_context, _search_cred, _machine_hit, _host, _map_note
    try:
        sessions, init_context, _search_cred, _machine_hit, _host, _map_note = await anyio.to_thread.run_sync(_register_sync)
    except ValueError as e:
        # Task524 P1-1a: 未注册 agent 等身份校验失败——客户端错返 400（原裸 500）
        return JSONResponse({"error": str(e)}, status_code=400)
    except Exception as e:
        logger.exception("HTTP /session/register 异常")
        return JSONResponse({"error": str(e)}, status_code=500)
    # 任务 2612281021 第③点（用户 12-28 裁定 MEM#152032）：主控注册时响应附待批批复清单——mine=本主控名下、
    # takeover=还没有认领人且原主控离线的单（在线只解锁不代管，MEM#151790）。主控 init 一眼看到自己该批什么，
    # 不用去翻广播债。只给 role=orchestrator 算（执行者注册不读台账、不打总线）；算不出给空清单，不阻塞注册。
    _pending = {"mine": [], "takeover": []}
    if body.get("role") == "orchestrator":
        try:
            from nexusos_xdr.approval_router import pending_approvals_for
            _pending = pending_approvals_for(agent)
        except Exception as _pe:  # noqa: BLE001 — 清单算不出不影响注册
            logger.debug(f"[presence] pending_approvals 计算失败（不阻塞 register）: {_pe}")
    # 任务 2612251444 第一层：响应里的检索凭据只回尾 4 位掩码——全值回显会被第一反应拼进命令文本、撞凭据类守卫建误单
    # （MEM#151791）；全值只经 _issue_search_cred 写进 05-System/Agent/<名>/ 下的静态检索凭据文件，封装检索命令从那里读
    from nexusos_xdr.credential import mask_credential_tail as _mask_tail
    return JSONResponse({
        "ok": True, "agent": agent, "active": list(sessions.keys()),
        "init_context": init_context,
        "pending_approvals": _pending,
        # 任务 2612300140 · G12：宿主会话号固定回传（没有给空串）——登记方据此知道在场记录认的是哪个窗口；
        # session_map 是顺手登记映射表的结果（did / exists / bound-elsewhere / skipped:* / error:*）
        "host_session": _host,
        "session_map": _map_note,
        **({"search_credential_id": _mask_tail(_search_cred)} if _search_cred else {}),
        **({"search_credential_refused": "machine_identity"} if _machine_hit else {}),
    })


async def http_session_unregister(request: Request) -> JSONResponse:
    """主动注销会话（persist 登出 / 清理幽灵 presence，Task572 未决#29）。

    Body: {"agent":"kimiapp","session_id":"注册时的会话标识","reason":"收工","force":false}
    语义:
      - 不在场 → {"ok":true,"removed":false}（幂等，仍 200）
      - session_id 与注册一致 → 本人注销，直接移除
      - 已 stale（>900s 无心跳）→ 移除（幽灵 presence 场景）
      - 仍活跃的他人会话 → 需 force=true，否则 409
    """
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "无效 JSON"}, status_code=400)
    agent = body.get("agent", "")
    if not agent:
        return JSONResponse({"error": "缺少 agent"}, status_code=400)
    try:
        result = await anyio.to_thread.run_sync(lambda: session_state.unregister_agent(
            agent=agent,
            session_id=body.get("session_id", ""),
            reason=body.get("reason", ""),
            force=bool(body.get("force", False)),
        ))
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    except Exception as e:
        logger.exception("HTTP /session/unregister 异常")
        return JSONResponse({"error": str(e)}, status_code=500)
    if result.get("refused"):
        return JSONResponse(
            {"ok": False, "removed": False, "error": result.get("error", "")},
            status_code=409,
        )
    return JSONResponse({"ok": True, "agent": agent, "removed": result.get("removed", False)})


async def http_session_heartbeat(request: Request) -> JSONResponse:
    """Agent 心跳更新（每 60s 调用）。

    Body: {"agent":"zcode","status":"working","current_task":"...","context_pct":45}

    2611192130 J1: 心跳同步落流 heartbeat 事件。聚合策略（防刷屏，60s 心跳
    全发=每 agent 日 1440 条不可接受）：**状态或 current_task 变化 → 立即发**
    （对账器靠它判会话活性段）；**无变化 → 300s 保底跳一条**（活性心跳证据，
    每 agent 日 ≤288 条）。内存 last-state 缓存，进程重启后首条必发（保守）。
    """
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "无效 JSON"}, status_code=400)
    agent = body.get("agent", "")
    if not agent:
        return JSONResponse({"error": "缺少 agent"}, status_code=400)
    def _hb_sync():
        sessions = session_state.heartbeat_agent(
            agent=agent,
            status=body.get("status", "working"),
            current_task=body.get("current_task", ""),
            context_pct=body.get("context_pct"),
            # 2611230963 乙：心跳透传角色与会话号（重建记录时按名单定角色用）
            session_id=body.get("session_id", ""),
            role=body.get("role", ""),
            host_session=body.get("host_session", ""),
        )
        return sessions, session_state.now_iso()
    try:
        sessions, hb_at = await anyio.to_thread.run_sync(_hb_sync)
    except ValueError as e:
        # Task538 修复3: validate_agent 失败——客户端错返 400（原裸 500）
        return JSONResponse({"error": str(e)}, status_code=400)
    except Exception as e:
        logger.exception("HTTP /session/heartbeat 异常")
        return JSONResponse({"error": str(e)}, status_code=500)
    # === 2611192130 J1: heartbeat 落流（聚合策略见 docstring）===
    try:
        import time as _t_hb
        # 状态键剥离易变尾巴（" round=N" 等）——waitmon 每 15s 轮询的 round 计数
        # 会击穿「状态变化才发」，剥离后同目标等待只按 300s 保底跳。
        _task_norm = str(body.get("current_task", "")).split(" round=")[0][:60]
        _cur = (str(body.get("status", "working")), _task_norm)
        _prev, _last_ts = _HB_LAST_EVENT.get(agent, (None, 0.0))
        _now = _t_hb.monotonic()
        if _cur != _prev or (_now - _last_ts) >= _HB_MIN_INTERVAL_SEC:
            if session_state.emit_system_event(
                agent, "heartbeat",
                detail=f"status={_cur[0]} task={_task_norm or '-'}"
                       + ("" if _cur == _prev else "（状态变化即时发）"),
            ):
                _HB_LAST_EVENT[agent] = (_cur, _now)
    except Exception as _hb_ev_err:
        logger.debug("[presence] heartbeat 事件落流失败（不影响心跳）: %s", type(_hb_ev_err).__name__)
    # === 任务 2612121018：长会话静态检索凭据定期续签（线程池异步，不阻塞心跳）===
    _hb_role = str((sessions.get(agent) or {}).get("role") or "executor")
    maybe_schedule_search_renewal(agent, _hb_role, status=str(body.get("status", "working")))
    return JSONResponse({"ok": True, "agent": agent, "heartbeat_at": hb_at})


async def http_session_host_session(request: Request) -> JSONResponse:
    """声明某 Agent 现在所在的宿主会话（任务 2612300134；ZCode 钩子每次工具调用刷一遍）。

    Body: {"agent":"zcode","host_session":"sess_…"}
    只动 host_session——不刷活性、不改状态与任务；记录不在时按 heartbeat_agent 的重建分支建一条带会话号与角色的。
    master_wake 只认这里的值定位主会话（唯一真源，不再读 LOOP.md、不再二次比对）。
    """
    try:
        body = await request.json()
    except ValueError:
        return JSONResponse({"error": "无效 JSON"}, status_code=400)
    agent = str(body.get("agent", "") or "")
    host_session = str(body.get("host_session", "") or "").strip()
    if not agent or not host_session:
        return JSONResponse({"error": "缺少 agent 或 host_session"}, status_code=400)
    try:
        result = await anyio.to_thread.run_sync(session_state.set_host_session, agent, host_session)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    except Exception as e:  # noqa: BLE001 — 路由兜底：任何异常都回 500 并留痕，不让总线崩
        logger.exception("HTTP /session/host-session 异常")
        return JSONResponse({"error": str(e)}, status_code=500)
    return JSONResponse({"ok": True, **result})


async def http_session_active(request: Request) -> JSONResponse:
    """查询所有活跃 Agent（轮询端点，给日常感知用）。"""
    active = await anyio.to_thread.run_sync(session_state.get_active_sessions)
    return JSONResponse({
        "active_count": len(active),
        "agents": active,
    })


async def http_session_event(request: Request) -> JSONResponse:
    """推送关键事件到事件流（op/done/block/alert）。

    Body: {"agent":"zcode","type":"done","detail":"完成简历修改","target":""}
    """
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "无效 JSON"}, status_code=400)
    agent = body.get("agent", "")
    event_type = body.get("type", "")
    if not agent or not event_type:
        return JSONResponse({"error": "缺少 agent 或 type"}, status_code=400)
    def _event_sync():
        evt = session_state.append_event(
            agent=agent,
            event_type=event_type,
            detail=body.get("detail", ""),
            target=body.get("target", ""),
        )
        routed = []
        if event_type == "broadcast":
            try:
                from nexusos_xdr.broadcast_router import route_broadcast_event
                routed = route_broadcast_event(evt)
            except Exception as exc:
                logger.warning("[session/event] broadcast route 失败: %s", exc)
        # 2612230025：answer 事件=存活证据——刷一次心跳，让被 900s 清理/注销移除的在場记录按墓碑复活
        # （heartbeat_agent 的重建分支回填 role/current_task/session_id，事件写 presence_recreated）。
        # 🔴 绝不写 type=init：观测层 check_gate_grace.sh 按 init 配对 init gate，误触=900s 窗内告警。
        # ValueError（非法名/退役名）吞掉：事件已落流，在场不复活，也不拒这次事件（对齐 /session/heartbeat 的 400 语义）。
        if event_type == "answer":
            try:
                session_state.heartbeat_agent(
                    agent,
                    status="working",
                    current_task=body.get("current_task", ""),
                    session_id=body.get("session_id", ""),
                    role=body.get("role", ""),
                    host_session=body.get("host_session", ""),
                )
            except ValueError:
                pass  # silent: 退役名/非法名不复活，事件主流程照走
            except Exception as _rv_err:  # noqa: BLE001 — 复活失败不影响事件主流程
                logger.warning("[session/event] answer 复活心跳失败: %s", type(_rv_err).__name__)
        return evt, routed
    try:
        evt, routed = await anyio.to_thread.run_sync(_event_sync)
    except ValueError as e:
        # Task524 P1-1b: 身份校验失败——客户端错返 400（原裸 500）
        return JSONResponse({"error": str(e)}, status_code=400)
    except Exception as e:
        logger.exception("HTTP /session/event 异常")
        return JSONResponse({"error": str(e)}, status_code=500)
    return JSONResponse({"ok": True, "event": evt, "routed": routed})


async def http_session_events(request: Request) -> JSONResponse:
    """拉取事件流（增量轮询）。

    Query: ?since=ISO时间戳&limit=100&agent=zcode&assert_pairs=1
    Task593: assert_pairs=1 时附带配对断言结果（断裂清单）；默认不带（零开销）。
    """
    qp = request.query_params
    since = qp.get("since", "")
    limit = int(qp.get("limit", "100"))
    agent_filter = qp.get("agent", "")
    events = await anyio.to_thread.run_sync(lambda: session_state.get_events(since=since, limit=limit, agent_filter=agent_filter))
    resp = {
        "count": len(events),
        "events": events,
    }
    # Task593: 配对断言旁路（可选；断言异常 fail-open 不影响原响应）
    if qp.get("assert_pairs") == "1":
        # Task639 P2: assert_ledger_pairs 是 O(n²)——events 量由调用方 limit
        # 控制（默认 100），超大 limit（如全量拉取）时拒绝扫描，防管理端点慢查询
        if len(events) > 1000:
            resp["pair_assertion"] = {
                "error": f"events={len(events)} > 1000，O(n²) 配对扫描拒绝执行，请用 since/limit 收窄",
            }
        else:
            try:
                breaks = session_state.assert_ledger_pairs(events)
                resp["pair_assertion"] = {
                    "checked": len(events),
                    "breaks": breaks,
                    "break_count": len(breaks),
                }
            except Exception as e:
                logger.warning("[Task593] assert_pairs 异常（fail-open）: %s", e)
                resp["pair_assertion"] = {"error": str(e)}
    return JSONResponse(resp)


async def http_session_broadcast(request: Request) -> JSONResponse:
    """广播消息给所有在线 Agent。

    Body: {"sender":"zcode","message":"我开始改init.md了","msg_type":"alert"}
    """
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "无效 JSON"}, status_code=400)
    sender = body.get("sender", body.get("agent", ""))
    message = body.get("message", "")
    msg_type = body.get("msg_type", "info")
    if not sender or not message:
        return JSONResponse({"error": "缺少 sender 或 message"}, status_code=400)
    try:
        result = await anyio.to_thread.run_sync(lambda: session_state.broadcast_message(sender, message, msg_type))
    except ValueError as e:
        # Task524 P1-1c: 身份校验失败——客户端错返 400（原裸 500）
        return JSONResponse({"error": str(e)}, status_code=400)
    except Exception as e:
        logger.exception("HTTP /session/broadcast 异常")
        return JSONResponse({"error": str(e)}, status_code=500)
    if isinstance(result, dict) and "event" in result:
        return JSONResponse({
            "ok": True,
            "event": result["event"],
            "routed": result.get("routed", []),
        })
    return JSONResponse({"ok": True, "event": result, "routed": []})


async def http_session_op_log(request: Request) -> JSONResponse:
    """声明操作意图（操作前调用，检测并发冲突）。

    Body: {"agent":"zcode","op":"edit","target":"/path/to/file","detail":"改排版"}
    Task1704 件一（池#285）：支持 "targets": ["/a", "/b", "相对/c"] 多目标
    （与 target 单串二选一或并存）；每目标逐条声明并归一化（相对/~/组合串
    拆分见 session_state.normalize_targets），冲突取并集。
    Returns: {"declared":true,"conflict":bool,"other_agent":"..."}
    """
    try:
        body = await request.json()
    except Exception:
        return JSONResponse({"error": "无效 JSON"}, status_code=400)
    agent = body.get("agent", "")
    op = body.get("op", "")
    target = body.get("target", "")
    targets_raw = body.get("targets") or []
    if not isinstance(targets_raw, list):
        return JSONResponse({"error": "targets 须为数组"}, status_code=400)
    all_targets = [t for t in ([target, *targets_raw] if target else targets_raw) if t]
    if not agent or not op or not all_targets:
        return JSONResponse({"error": "缺少 agent/op/target(s)"}, status_code=400)
    try:
        merged: dict = {"declared": True, "conflict": False, "other_agent": "", "detail": ""}
        for t in all_targets:
            result = await anyio.to_thread.run_sync(
                lambda _t=t: session_state.declare_op(agent, op, _t, body.get("detail", "")))
            if result.get("conflict"):
                merged["conflict"] = True
                merged["other_agent"] = result.get("other_agent", "")
                merged["detail"] = result.get("detail", "")
            if result.get("detail_changed"):
                merged["detail_changed"] = True
        return JSONResponse(merged)
    except ValueError as e:
        # Task517: 未注册 agent 等身份校验失败——客户端错返 400（原裸 500）
        return JSONResponse({"error": str(e)}, status_code=400)
    except Exception as e:
        logger.exception("HTTP /session/op-log 异常")
        return JSONResponse({"error": str(e)}, status_code=500)



async def http_session_op_log_query(request: Request) -> JSONResponse:
    """查询最近操作声明（只读，与 POST /session/op-log 同 URL，按 method 区分）。

    Query:
        ?target=<文件路径>  可选，过滤指定 target
        ?within=<秒>        可选，默认 120，只返回 N 秒内的声明
    Returns:
        {"ops": [{"target","agent","op","ts","detail"}, ...], "count": N}
    Task1704 件一（池#285）：匹配改归一化口径（session_state.query_recent_ops，
    exact-归一化或 basename 命中）——治相对路径/~/组合串声明永不命中的误报。
    """
    qp = request.query_params
    target = qp.get("target", "")
    try:
        within = int(qp.get("within", "120"))
    except ValueError:
        within = 120

    try:
        ops = session_state.query_recent_ops(target=target, within=within)
    except Exception as exc:
        return JSONResponse({"ops": [], "count": 0, "error": str(exc)})
    return JSONResponse({"ops": ops, "count": len(ops)})


