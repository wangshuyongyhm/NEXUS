"""escalation.py — NEXUS 2.0 上报入口：CLI + 定档 + 触达写入 + ticket 建立（任务 2612300122）。

接口契约：task/2612300118-loop-nexus2-escalation/input/design.md §2.1（CLI）/ §2.3（路由表）/ §2.4（路由流程）。
四档判定只读 approval_router.authorization_chain() 的返回（loop | task | peer | none），这里不另写一套；
也不调 approval_router.route()——它与守卫申请台账硬耦合，上报走自己的 ticket 台账（escalation_ledger）。

触达（design §2.4 第 2 步）：
  loop / task（具名主控）→ 总线点名广播（target=主控名）；总线没把它落进主控的 pending（请求失败，或 200 但 routed 里没有它）
                          才直写 B-mode pending——与 master_pulse 同一条纪律：总线通了就不重复落一条（pending 积压按条数报警）
  peer                 → approval_router._least_busy(在线活跃主控) 选人后同上；一个同伴都没有 → 按 none 走用户
                          （2.0 没有 user-pool 档：邮件一律即时直发）
  none 或 redline=true → notify_push.queue_approval(immediate=mail.immediate) 即时单发邮件 + 呈报事件

局部导入纪律：approval_router / notify_push / session_state 只在函数内 import（照 dispatchd.py:976 先例）——
模块级 import 会把 launchd 定时直跑的 approval_router.py / master_pulse.py 拖下水（0114 模块级 NameError 整轮死）；
它们反过来 import escalation_* 绝对禁止（B 单 dispatcher 也只按 §2.2 契约读台账，不 import 这里）。
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.request
from datetime import datetime
from pathlib import Path

from nexusos_xdr import escalation_ledger as ledger

ROUTING_YAML = Path(__file__).resolve().parent / "etc" / "escalation-routing.yaml"
TYPES = ("req_blocked", "need_decision", "stall_alert", "status_report", "custom")
USAGE = ("用法：nexus-escalate.sh <事件类型> <内容文本> [--from <agent>] [--loop <loop_id>] [--task <task_id>]"
         "（事件类型：req_blocked / need_decision / stall_alert / status_report / custom）"
         "｜nexus-escalate.sh --status [ticket_id]｜--ack <ticket_id>｜--resolve <ticket_id> <备注>")


def _cfg(path: Path | None = None) -> dict:
    """路由表（结构照 approval-routing.yaml，加载照 approval_router._cfg）。"""
    import yaml
    p = Path(path or os.environ.get("NEXUS_ESCALATION_ROUTING_YAML") or ROUTING_YAML)
    with open(p, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def _so():
    """守卫判定模块：授权链读在跑 LOOP 预授权行与当前任务记录都走它（与 approval_router._so 同一份模块对象）。"""
    from nexusos_xdr import approval_router as ar
    return ar._so()


def route_tier(rec: dict, cfg: dict, so=None, auths=None, orchestrators=None, ledger_req=None) -> dict:
    """定档：原样拿 authorization_chain 的 {tier, orchestrator, loop_id, task_id, basis}；peer 档由 _least_busy 在在线活跃主控里选人。
    orchestrators=None 时查总线在线活跃主控（approval_router.online_orchestrators）；测试注入 [{agent, status}]。
    peer 一个同伴都没有 → tier 改 none（2.0 没有 user-pool：邮件一律即时直发）。"""
    from nexusos_xdr import approval_router as ar
    orches = list(orchestrators) if orchestrators is not None else ar.online_orchestrators()
    names = [o.get("agent") for o in orches if o.get("agent")]
    chain = dict(ar.authorization_chain(rec, cfg, so_mod=so, auths=auths, online=names))
    if chain.get("tier") != "peer":
        return chain
    agent = str(rec.get("agent") or "")
    load = ledger_req if ledger_req is not None else (so or _so()).load_requests()
    pick = ar._least_busy(orches, load, exclude=agent)
    if pick:
        chain["orchestrator"] = pick
    else:
        chain.update(tier="none", orchestrator="")
        chain["basis"] = f"{chain.get('basis') or ''}；无在线同伴主控→转用户"
    return chain


def is_redline(etype: str, cfg: dict) -> bool:
    return bool((((cfg.get("escalation") or {}).get("types") or {}).get(etype) or {}).get("redline"))


def mail_immediate(cfg: dict) -> bool:
    """2.0 上报邮件默认即时单发（mail.immediate，缺省 true；不走 approval 的 immediate_rules 白名单）。"""
    return bool((cfg.get("mail") or {}).get("immediate", True))


def _post_broadcast(message: str, target: str) -> dict:
    """POST /session/broadcast（payload 同 approval_router.broadcast；地址与 sender 也取它的那两个取值器）。
    返回 {ok, routed: [落进 pending 的 agent], detail}——总线 200 但 routed 里没有目标，等于没落进任何 pending。"""
    from nexusos_xdr import approval_router as ar
    payload = {"sender": ar._sender(), "msg_type": "alert", "target": (target or "").strip(), "message": message}
    try:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(ar._alert_url(), data=body, headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=3.0) as resp:
            data = json.loads(resp.read().decode("utf-8") or "{}")
        routed = [str(r.get("agent") or "") for r in (data.get("routed") or []) if isinstance(r, dict)]
        return {"ok": True, "routed": routed, "detail": f"ok {resp.status} routed={routed}"}
    except Exception as e:  # noqa: BLE001 — 发不出去只回报，触达据此改走 B-mode
        return {"ok": False, "routed": [], "detail": f"err {type(e).__name__}: {str(e)[:60]}"}


def _append_bmode(message: str, path: Path, now: float) -> str:
    """直写 B-mode pending（master_pulse._append_bmode 同款格式：ts/from/message/msg_type）。"""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        rec = {"ts": datetime.fromtimestamp(now).astimezone().isoformat(timespec="seconds"),
               "from": "escalation", "message": message, "msg_type": "alert"}
        with path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        return "ok"
    except Exception as e:  # noqa: BLE001
        return f"err {type(e).__name__}"


def _pending_path(agent: str) -> Path:
    from nexusos_xdr.hooks._adapter_paths import pending_path
    return pending_path(agent)


def deliver_master(target: str, message: str, now: float) -> dict:
    """具名主控触达：广播 → 没落进它的 pending 就直写。返回 {ok, channel: broadcast|bmode|none, detail}。"""
    res = _post_broadcast(message, target)
    if res["ok"] and target.lower() in [a.lower() for a in res["routed"]]:
        return {"ok": True, "channel": "broadcast", "detail": res["detail"]}
    b = _append_bmode(message, _pending_path(target), now)
    if b.startswith("ok"):
        return {"ok": True, "channel": "bmode", "detail": f"{res['detail']} | bmode {b}"}
    return {"ok": False, "channel": "none", "detail": f"{res['detail']} | bmode {b}"}


def deliver_user(ticket: dict, message: str, now: float, cfg: dict) -> dict:
    """用户触达：摘要池即时单发（queue_approval）+ 呈报事件。返回 {ok, channel: mail, detail}。"""
    from nexusos_xdr import approval_router as ar
    from nexusos_xdr import session_state
    tid = str(ticket.get("ticket_id") or "")
    title = f"[需你决定] 上报 {ticket.get('type')} {tid}（{ticket.get('from')}）"
    try:
        pooled = ar._np().queue_approval(title, message, tid, "escalation", immediate=mail_immediate(cfg), now=now)
    except Exception as e:  # noqa: BLE001 — 邮件发不出也要把状态落下，dispatcher 会再催
        pooled = f"err {type(e).__name__}"
    try:
        session_state.emit_system_event(ar._sender(), "escalation_user",
                                        detail=f"[上报·{ticket.get('type')}] {tid} {message}", target=tid)
    except Exception as e:  # noqa: BLE001 — 呈报事件是附带品：发流失败只记进 detail，不影响触达结论
        pooled = f"{pooled} | emit-err {type(e).__name__}"
    return {"ok": not str(pooled).startswith(("err", "deliver_failed")), "channel": "mail", "detail": str(pooled)}


def _message(ticket: dict) -> str:
    """给主控 / 用户看的一段话：编号、类型、正文、来路、确认与结票命令、授权链依据。"""
    tid = ticket["ticket_id"]
    where = " ".join(f"{k}={ticket[k]}" for k in ("loop_id", "task_id") if ticket.get(k))
    head = f"@{ticket['target']} " if ticket["target"] != "user" else ""
    return (f"{head}[escalation {ticket['type']}] {tid}：{ticket['content']}"
            f"（from {ticket['from']}{' ' + where if where else ''}）"
            f"｜确认收到：bash 05-System/自动化脚本/nexusos_xdr/nexus-escalate.sh --ack {tid}"
            f"｜结票：--resolve {tid} <备注>｜授权链：{ticket.get('basis') or ticket['tier']}")


def escalate(etype: str, content: str, frm: str, loop_id: str = "", task_id: str = "", cfg: dict | None = None,
             now: float | None = None, so=None, auths=None, orchestrators=None) -> dict:
    """出一张票并触达。返回 {ticket_id, tier, target, delivered, state, channel, detail}——tier / target 如实，失败时 delivered=False。"""
    if etype not in TYPES:
        raise ValueError(f"事件类型只认 {' / '.join(TYPES)}：{etype}")
    if not (content or "").strip():
        raise ValueError("内容文本不能为空")
    cfg = _cfg() if cfg is None else cfg
    now = time.time() if now is None else float(now)
    rec = {"agent": frm, "rule": "escalation", "type": etype, "path": None}
    chain = route_tier(rec, cfg, so=so, auths=auths, orchestrators=orchestrators)
    redline = is_redline(etype, cfg)
    target = "" if chain["tier"] == "none" else str(chain.get("orchestrator") or "")
    to_user = not target or redline
    tid = ledger.new_ticket_id()
    ticket = {"ticket_id": tid, "ts": ledger.now_iso(), "ts_epoch": now, "from": frm, "type": etype,
              "content": content.strip(), "loop_id": loop_id, "task_id": task_id, "tier": chain["tier"],
              "target": "user" if to_user else target, "basis": str(chain.get("basis") or ""),
              "redline": redline, "state": "open", "nudges": 0, "note": ""}
    ledger.append_ticket(ticket)
    ledger.transition(tid, "routed", now=now, actor="escalation")
    message = _message(ticket)
    if to_user:
        d = deliver_user(ticket, message, now, cfg)
    else:
        d = deliver_master(target, message, now)
    result = {"delivered": d["ok"], "deliver_channel": d["channel"], "deliver_detail": d["detail"][:200]}
    if to_user:
        result["queue_user_at"] = now
    if d["ok"]:
        ledger.transition(tid, "delivered", now=now, actor="escalation", extra=result)
    else:
        ledger.append_ticket({"ticket_id": tid, **result})   # 留在 routed，交给 dispatcher 催办 / 升级
    return {"ticket_id": tid, "tier": ticket["tier"], "target": ticket["target"], "delivered": d["ok"],
            "state": "delivered" if d["ok"] else "routed", "channel": d["channel"], "detail": d["detail"]}


def _actor() -> str:
    return (os.environ.get("NEXUS_AGENT") or os.environ.get("USER") or "user").strip()


def _parse_escalate(argv: list[str]) -> dict:
    """<事件类型> <内容文本> [--from x] [--loop x] [--task x]；--from 缺省取 NEXUS_AGENT / USER。"""
    pos: list[str] = []
    opts: dict[str, str] = {}
    i = 0
    while i < len(argv):
        tok = argv[i]
        if tok in ("--from", "--loop", "--task"):
            if i + 1 >= len(argv):
                raise ValueError(f"{tok} 缺值")
            opts[tok[2:]] = argv[i + 1]
            i += 2
            continue
        if tok.startswith("--"):
            raise ValueError(f"不认识的选项 {tok}")
        pos.append(tok)
        i += 1
    if len(pos) != 2:
        raise ValueError(USAGE)
    return {"etype": pos[0], "content": pos[1], "frm": opts.get("from") or _actor(),
            "loop_id": opts.get("loop", ""), "task_id": opts.get("task", "")}


def status(ticket_id: str = "") -> dict:
    """--status：不带编号=全量按状态分组；带编号=单票详情（折叠后的整条记录）。"""
    if ticket_id:
        rec = ledger.get_ticket(ticket_id)
        if not rec:
            raise LookupError(f"票不存在：{ticket_id}")
        return rec
    return ledger.tickets_by_state()


def ack(ticket_id: str, actor: str = "") -> dict:
    ok, msg = ledger.transition(ticket_id, "acknowledged", actor=actor)
    rec = ledger.get_ticket(ticket_id) or {}
    return {"ok": ok, "ticket_id": ticket_id, "state": rec.get("state"), "from_state": msg if ok else "",
            "error": "" if ok else msg}


def resolve(ticket_id: str, note: str = "", actor: str = "") -> dict:
    ok, msg = ledger.transition(ticket_id, "resolved", actor=actor, note=note)
    rec = ledger.get_ticket(ticket_id) or {}
    return {"ok": ok, "ticket_id": ticket_id, "state": rec.get("state"), "from_state": msg if ok else "",
            "error": "" if ok else msg}


def main(argv: list[str] | None = None) -> int:
    """CLI：出票输出一行 JSON {ticket_id, tier, target, delivered, …}；--status 输出多行 JSON。退出码 0 成功 / 1 业务失败 / 2 用法错误。"""
    argv = list(sys.argv[1:] if argv is None else argv)
    code = 0
    try:
        if not argv:
            raise ValueError(USAGE)
        head, rest = argv[0], argv[1:]
        if head == "--status":
            if len(rest) > 1:
                raise ValueError("用法：--status [ticket_id]")
            out = status(rest[0] if rest else "")
        elif head == "--ack":
            if len(rest) != 1:
                raise ValueError("用法：--ack <ticket_id>")
            out = ack(rest[0], _actor())
            code = 0 if out["ok"] else 1
        elif head == "--resolve":
            if not rest:
                raise ValueError("用法：--resolve <ticket_id> <备注>")
            out = resolve(rest[0], " ".join(rest[1:]), _actor())
            code = 0 if out["ok"] else 1
        elif head.startswith("--"):
            raise ValueError(f"不认识的选项 {head}｜{USAGE}")
        else:
            out = escalate(**_parse_escalate(argv))
    except (ValueError, LookupError) as e:
        out, code = {"ok": False, "error": str(e)}, 2
    except Exception as e:  # noqa: BLE001 — 任何内部错误都以一行 JSON 回报，不吐栈
        out, code = {"ok": False, "error": f"{type(e).__name__}: {e}"}, 1
    print(json.dumps(out, ensure_ascii=False, indent=2 if argv[:1] == ["--status"] else None))
    return code


if __name__ == "__main__":
    sys.exit(main())
