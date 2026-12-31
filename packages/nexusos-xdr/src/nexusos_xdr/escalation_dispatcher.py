#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""escalation_dispatcher.py — Escalation 2.0 的 dispatcher 线程（任务 2612300123；设计 task/2612300118-loop-nexus2-escalation/input/design.md §2.2、§3）。

xdr 进程内的 daemon 线程，每 ESCALATION_INTERVAL 秒读一次 ticket 台账，盯「路由后没人确认」的票，按票龄（建立至今）升级：
  档 1  ≥ peer_after_min    催一次，换同伴：在线且活跃的同伴主控里挑最闲的一位（不算现任目标和上报人），点名广播给它；
                            路由给用户的票（user / user-pool）不换——批复权是用户专属，同 approval_router 换路边界①
  档 2  ≥ user_after_min    催一次，邮件用户（notify_push.queue_approval(immediate=True)，2.0 上报邮件一律即时单发）
  判死  ≥ dead_after_hours  标 dead（终态；判死只在本线程）
盯 routed / delivered / escalated 三种状态的票。escalated 也盯：换同伴后广播没发出去的票停在 escalated，不盯就到不了档 2 和判死。

幂等：每票每档只走一次，标记落在票上——nudges 是本线程走完的档数（0 / 1 / 2），每走一档追加一行 nudges+1；换同伴那档同时落
state=escalated + escalated_at，广播发出去再落 state=delivered。dead 是终态，天然不重。先落账再发（照 approval_router.route：
先告警后落状态，中间崩一次重试就重复告警）。别的组件若也要改 nudges，得换标记。
认不出 ts 的票判不了票龄，不动。

台账只按 design.md §2.2 契约读写，不 import escalation_ledger（A 单产物）——联调时换成真 import：
  _load_tickets_contract ≡ load_tickets；_append_ticket_contract ≡ append_ticket；
  _transfer ≡ transition(as_dispatcher=True)（行格式相同：state、<状态>_at（epoch 秒）、at（ISO）、actor、note、extra）。阈值读 escalation-routing.yaml 的 escalation.nudges（也是 A 单产物；文件不在或读不了按内置缺省）。

纪律：approval_router / notify_push 一律函数内局部导入——它们被 launchd 直跑，模块级坏 import 会拖死定时任务（0114 NameError 先例）。
"""
from __future__ import annotations

import fcntl
import json
import logging
import os
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, Optional

logger = logging.getLogger(__name__)

ESCALATION_INTERVAL = 30  # 秒：与 PATROL_INTERVAL 同拍距
WATCHED_STATES = ("routed", "delivered", "escalated")
USER_TARGETS = ("", "user", "user-pool")
DEFAULT_NUDGES = {"peer_after_min": 30.0, "user_after_min": 60.0, "dead_after_hours": 24.0}
ROUTING_YAML = Path(__file__).resolve().parent / "etc" / "escalation-routing.yaml"

_esc_lock = threading.Lock()
_escalation_dispatcher_thread: Optional["threading.Thread"] = None


def tickets_file() -> Path:
    return Path(os.environ.get("NEXUS_ESCALATION_TICKETS_FILE")
                or (Path.home() / ".nexus" / "xdr" / "escalation-tickets.jsonl")).expanduser()


def state_file() -> Path:
    return Path(os.environ.get("NEXUS_ESCALATION_DISPATCHER_STATE")
                or (Path.home() / ".nexus" / "xdr" / "escalation-dispatcher.json")).expanduser()


def _cfg(path: Optional[Path] = None) -> dict:
    """路由表：env NEXUS_ESCALATION_ROUTING_YAML > 包内 etc/escalation-routing.yaml。文件不在或读不了返回 {}（阈值走缺省）。"""
    import yaml

    p = Path(path or os.environ.get("NEXUS_ESCALATION_ROUTING_YAML") or ROUTING_YAML)
    try:
        with open(p, encoding="utf-8") as f:
            return yaml.safe_load(f) or {}
    except (OSError, yaml.YAMLError):
        return {}


def nudges_cfg(cfg: Optional[dict] = None) -> dict:
    """三档阈值（分钟 / 小时）：路由表 escalation.nudges 里的正数覆盖内置缺省。"""
    over = ((cfg if cfg is not None else _cfg()).get("escalation") or {}).get("nudges") or {}
    out = dict(DEFAULT_NUDGES)
    if isinstance(over, dict):
        for key, default in DEFAULT_NUDGES.items():
            raw = over.get(key, default)
            if isinstance(raw, (int, float)) and not isinstance(raw, bool) and raw > 0:
                out[key] = float(raw)
    return out


# ── 台账契约桩（§2.2：JSONL 追加 + 整读折叠；原子转移走 flock 旁锁 <台账>.lock）──────────

def _load_tickets_contract(path: Optional[Path] = None) -> Dict[str, dict]:
    """{ticket_id: 折叠后的票}：一行一票一次变更，后写的键覆盖先写的，坏行跳过，文件不在返回空表。"""
    folded: Dict[str, dict] = {}
    try:
        lines = Path(path or tickets_file()).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return folded
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except ValueError:
            continue
        if isinstance(rec, dict) and rec.get("ticket_id"):
            folded[rec["ticket_id"]] = {**folded.get(rec["ticket_id"], {}), **rec}
    return folded


def _append_ticket_contract(rec: dict, path: Optional[Path] = None,
                            expect: Optional[Callable[[dict], bool]] = None) -> bool:
    """追加一行。给了 expect：在旁锁里先重读，这张票现在还符合 expect 才写（ack / resolve / reroute 共用这把锁），否则不写返回 False。"""
    p = Path(path or tickets_file()).expanduser()
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.with_name(p.name + ".lock").open("a") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        try:
            if expect is not None and not expect(_load_tickets_contract(p).get(rec.get("ticket_id")) or {}):
                return False
            with p.open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        finally:
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
    return True


def _transfer(ticket_id: str, to: str, path: Optional[Path] = None, note: str = "", extra: Optional[dict] = None,
              now: Optional[float] = None, expect: Optional[Callable[[dict], bool]] = None) -> bool:
    """状态转移桩：同一把旁锁里重读 → 票还符合 expect 才追加（防读完台账之后被人 ack）→ 写后复核。不做白名单校验（那是真台账的事）。"""
    now = time.time() if now is None else float(now)
    row: Dict[str, Any] = {"ticket_id": ticket_id, "state": to, f"{to}_at": now,
                           "at": datetime.fromtimestamp(now).astimezone().isoformat(timespec="seconds"), "actor": "dispatcher"}
    if note:
        row["note"] = note
    row.update(extra or {})
    return _append_ticket_contract(row, path, expect=expect)


def _ticket_ts(ticket: dict) -> Optional[float]:
    """票的建立时刻（epoch 秒）：ts_epoch 优先，其次 ts（数字直接用，ISO 串就解析）；认不出返回 None。"""
    for key in ("ts_epoch", "ts"):
        raw = ticket.get(key)
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            return float(raw)
        try:
            return datetime.fromisoformat(str(raw or "").replace("Z", "+00:00")).timestamp()
        except (TypeError, ValueError):
            continue
    try:
        return datetime.fromisoformat(str(raw or "").replace("Z", "+00:00")).timestamp()
    except (TypeError, ValueError):
        return None


def _nudges(ticket: dict) -> int:
    try:
        return int(ticket.get("nudges") or 0)
    except (TypeError, ValueError):
        return 0


def _pending(cur: dict) -> bool:
    """这张票还归 dispatcher 管：状态在盯防之列，且没人确认、没结票。"""
    return str(cur.get("state") or "") in WATCHED_STATES and not (cur.get("ack_at") or cur.get("resolved_at"))


# ── 出口（测试换替身；缺省实现一律函数内局部导入）────────────────────────────────────────

def _pick_peer(ticket: dict, now: float) -> Optional[str]:
    """换给谁：在线且活跃的同伴主控里最闲的一位（不算现任目标和上报人）；没有返回 None。"""
    from nexusos_xdr import approval_router

    try:
        ledger = approval_router._so().load_requests()
    except Exception:  # noqa: BLE001 — 守卫台账读不了就只按闲忙与名字挑
        ledger = {}
    current = str(ticket.get("target") or "")
    reporter = str(ticket.get("from") or "")
    peers = [o for o in approval_router.online_orchestrators(now=now)
             if str((o or {}).get("agent") or "") not in ("", current, reporter)]
    return approval_router._least_busy(peers, ledger)


def nudge_message(ticket: dict, peer: str, minutes: float) -> str:
    tid = ticket.get("ticket_id")
    return (f"@{peer} 升级催办 {tid}（{ticket.get('type')}；上报人 {ticket.get('from')}；原给 {ticket.get('target') or '—'}，"
            f"{int(minutes)} 分钟没人确认，转给你）：{str(ticket.get('content') or '')[:120]}"
            f"｜确认收到：nexus-escalate.sh --ack {tid}")


def _tell_peer(ticket: dict, peer: str, minutes: float) -> str:
    """点名广播给新同伴（总线按 target 投递）。返回通道结果串：ok 200 | err …"""
    from nexusos_xdr import approval_router

    return approval_router.broadcast(nudge_message(ticket, peer, minutes), target=peer, msg_type="alert")


def _mail_user(ticket: dict, now: float, minutes: float) -> str:
    """邮件用户：进审批摘要池并立刻发。返回通道结果串：sent N | queued_silent | deliver_failed …"""
    from nexusos_xdr import notify_push

    tid = ticket.get("ticket_id")
    body = (f"{ticket.get('from')} 上报的 {tid}（{ticket.get('type')}）已 {int(minutes)} 分钟没人确认："
            f"{str(ticket.get('content') or '')[:160]}｜确认收到：nexus-escalate.sh --ack {tid}；结票：--resolve {tid} <备注>")
    return notify_push.queue_approval(f"升级待确认 {tid}（{ticket.get('type')}）", body, str(tid), "escalation",
                                      immediate=True, now=now)


# ── 一轮 ─────────────────────────────────────────────────────────────────────

def _rung_peer(ticket: dict, th: dict, now: float, path: Optional[Path],
               expect: Callable[[dict], bool]) -> Dict[str, Any]:
    tid, minutes = ticket["ticket_id"], (now - _ticket_ts(ticket)) / 60.0
    target = str(ticket.get("target") or "")
    peer = None if target in USER_TARGETS else _pick_peer(ticket, now)
    detail = {"delivered": False, "deliver_channel": "broadcast"}
    if not peer:
        why = "路由给用户的票不换路" if target in USER_TARGETS else "没有在线可换的同伴"
        book = {"ticket_id": tid, "nudges": 1, "note": f"dispatcher：{why}，档 1 跳过"}
        return {"action": "peer-skip"} if _append_ticket_contract(book, path, expect=expect) else {}
    note = f"dispatcher：{th['peer_after_min']:g} 分钟没人确认，{target or '—'} → {peer}"
    if not _transfer(tid, "escalated", path, note=note, extra={"nudges": 1, "target": peer, "reroute_from": target}, now=now, expect=expect):
        return {}
    alert = _tell_peer(ticket, peer, minutes)
    ok = alert.startswith("ok")
    detail.update(delivered=ok, deliver_detail=alert[:60])
    if ok:
        _transfer(tid, "delivered", path, extra=detail, now=now, expect=_pending)
    else:
        _append_ticket_contract({"ticket_id": tid, **detail}, path, expect=_pending)
    return {"action": "peer", "peer": peer, "delivered": ok, "alert": alert[:60]}



def _rung_user(ticket: dict, th: dict, now: float, path: Optional[Path],
               expect: Callable[[dict], bool]) -> Dict[str, Any]:
    tid, minutes = ticket["ticket_id"], (now - _ticket_ts(ticket)) / 60.0
    book = {"ticket_id": tid, "nudges": 2, "note": f"dispatcher：{th['user_after_min']:g} 分钟没人确认，邮件用户"}
    if not _append_ticket_contract(book, path, expect=expect):
        return {}
    pooled = str(_mail_user(ticket, now, minutes))
    _append_ticket_contract({"ticket_id": tid, "deliver_channel": "mail", "deliver_detail": pooled[:60]}, path, expect=_pending)
    return {"action": "user-mail", "pool": pooled[:60]}


def _advance(ticket: dict, th: dict, now: float, path: Optional[Path]) -> Dict[str, Any]:
    """这张票这一轮走哪一档（一轮一票最多一步）；不到档或不该动返回空表。"""
    tid = ticket["ticket_id"]
    ts = _ticket_ts(ticket)
    if ts is None:
        return {}
    minutes, hours = (now - ts) / 60.0, (now - ts) / 3600.0
    if hours >= th["dead_after_hours"]:
        note = f"dispatcher：超过 {th['dead_after_hours']:g} 小时没人确认，判死"
        return {"action": "dead"} if _transfer(tid, "dead", path, note=note, now=now, expect=_pending) else {}
    count = _nudges(ticket)
    if count == 0 and minutes >= th["peer_after_min"]:
        return _rung_peer(ticket, th, now, path, lambda cur: _pending(cur) and _nudges(cur) == 0)
    if count == 1 and minutes >= th["user_after_min"]:
        return _rung_user(ticket, th, now, path, lambda cur: _pending(cur) and _nudges(cur) == 1)
    return {}


def load_state(path: Optional[Path] = None) -> dict:
    try:
        data = json.loads(Path(path or state_file()).read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(state: dict, path: Optional[Path] = None) -> None:
    """原子写：先写临时文件再 replace（照 master_wake.save_state）。"""
    target = Path(path or state_file())
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, target)


def dispatch_once(now: Optional[float] = None, cfg: Optional[dict] = None,
                  tickets_path: Optional[Path] = None) -> Dict[str, dict]:
    """跑一轮，返回 {ticket_id: 这一轮对它做了什么}。一张票出错不影响其他票。"""
    now = time.time() if now is None else float(now)
    th = nudges_cfg(cfg)
    done: Dict[str, dict] = {}
    with _esc_lock:
        tickets = _load_tickets_contract(tickets_path)
        for tid in sorted(tickets):
            ticket = tickets[tid]
            if not _pending(ticket):
                continue
            try:
                result = _advance(ticket, th, now, tickets_path)
            except Exception as e:  # noqa: BLE001 — 一张票出错不拦其他票；下一轮再来
                logger.exception("[escalation-dispatcher] %s 这一轮没处理成", tid)
                result = {"action": "error", "error": f"{type(e).__name__}: {e}"[:120]}
            if result:
                done[tid] = result
        state = load_state()
        state.update({"rounds": int(state.get("rounds") or 0) + 1, "last_run": now, "last_actions": done})
        save_state(state)
    return done


# ── 线程 ─────────────────────────────────────────────────────────────────────

_esc_stop = threading.Event()


def _escalation_loop() -> None:
    logger.info("[escalation-dispatcher] 升级 dispatcher 线程启动（间隔 %ss）", ESCALATION_INTERVAL)
    while not _esc_stop.is_set():
        try:
            done = dispatch_once()
            if done:
                logger.info("[escalation-dispatcher] 本轮动作 %s", done)
        except Exception as e:  # noqa: BLE001 — 一轮失败不中断线程；派单、回调与在场投影照常
            logger.exception("[escalation-dispatcher] 本轮异常（不中断循环）")
        _esc_stop.wait(ESCALATION_INTERVAL)


def start_escalation_dispatcher_thread() -> "threading.Thread":
    """启动升级 dispatcher daemon 线程（幂等：线程还活着就直接返回它）。"""
    global _escalation_dispatcher_thread
    with _esc_lock:
        if _escalation_dispatcher_thread is not None and _escalation_dispatcher_thread.is_alive():
            return _escalation_dispatcher_thread
        _escalation_dispatcher_thread = threading.Thread(
            target=_escalation_loop, name="escalation-dispatcher", daemon=True)
        _escalation_dispatcher_thread.start()
        return _escalation_dispatcher_thread
