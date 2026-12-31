"""escalation_ledger.py — NEXUS 2.0 上报 ticket 台账（任务 2612300122；契约 task/2612300118-loop-nexus2-escalation/input/design.md §2.2）。

模式 A：追加 + 折叠，与守卫申请台账（sensitive-requests.jsonl）同构——
  append_ticket  追加一行（靠单行 append 的原子性，不加锁）
  load_tickets   整读，按 ticket_id 折叠 {**old, **new}，坏行跳过
  transition     状态转移（ack / resolve / 换路）：读-判-写放在台账旁锁 <台账>.lock 里（flock）——
                 台账只追加，两个进程同时「读到同一状态、各追加一行」会双成功，纯 RCW 不够（sensitive_ops.claim_request 同族）
状态机（VALID_TRANSITIONS 白名单，照 task_state.VALID_TRANSITIONS 的写法）：
  open → routed → delivered → acknowledged → resolved
  任意前置态 → escalated；escalated → delivered → acknowledged → resolved（escalated 也可直接 acknowledged：升级票被手动处理后的确认）
  任意态 → dead——只有 dispatcher 可判（transition(as_dispatcher=True)），CLI 的 ack / resolve 走不到
只用标准库。路径：env NEXUS_ESCALATION_TICKETS_FILE > ~/.nexus/xdr/escalation-tickets.jsonl（测试一律指临时目录）。
"""
from __future__ import annotations

import contextlib
import json
import os
import time
import uuid
from datetime import datetime
from pathlib import Path

try:
    import fcntl
except ImportError:  # pragma: no cover — 没有 flock 的平台退化为无锁
    fcntl = None

DEFAULT_TICKETS_FILE = "~/.nexus/xdr/escalation-tickets.jsonl"
STATES = ("open", "routed", "delivered", "acknowledged", "resolved", "escalated", "dead")
VALID_TRANSITIONS = {
    "open": {"routed", "escalated", "dead"},
    "routed": {"delivered", "escalated", "dead"},
    "delivered": {"acknowledged", "escalated", "dead"},
    "acknowledged": {"resolved", "escalated", "dead"},
    "resolved": {"dead"},
    "escalated": {"delivered", "acknowledged", "dead"},
    "dead": set(),
}
# 进入某状态时一并落下的时刻字段（epoch 秒；dispatcher 算超时用）
STATE_AT = {"routed": "routed_at", "delivered": "delivered_at", "acknowledged": "ack_at",
            "resolved": "resolved_at", "escalated": "escalated_at", "dead": "dead_at"}
# 状态分组视图里每张票露出的字段（正文 content 只在单票详情里给）
SUMMARY_FIELDS = ("ticket_id", "ts", "from", "type", "tier", "target", "nudges", "note")


def now_iso() -> str:
    """本地时区 ISO 时间戳（秒精度），与 sensitive_ops.now_iso 同口径。"""
    return datetime.now().astimezone().isoformat(timespec="seconds")


def tickets_path(path=None) -> Path:
    raw = os.environ.get("NEXUS_ESCALATION_TICKETS_FILE", "").strip()
    return Path(path or raw or DEFAULT_TICKETS_FILE).expanduser()


def new_ticket_id() -> str:
    """ESC-<uuid4 前 8 位 hex>。"""
    return "ESC-" + uuid.uuid4().hex[:8]


def append_ticket(rec: dict, path=None) -> None:
    p = tickets_path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def load_tickets(path=None) -> dict:
    """整读折叠：同一 ticket_id 后写的键覆盖先写的；坏行、没编号的行跳过。"""
    p = tickets_path(path)
    folded: dict = {}
    try:
        lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return folded
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(rec, dict) and rec.get("ticket_id"):
            folded[rec["ticket_id"]] = {**folded.get(rec["ticket_id"], {}), **rec}
    return folded


def get_ticket(ticket_id: str, path=None) -> dict | None:
    return load_tickets(path).get(ticket_id)


def tickets_by_state(path=None, now: float | None = None) -> dict:
    """{counts: {状态: 张数}, by_state: {状态: [票摘要…]}, total}；摘要带 age_s（建票至今秒数）。没有票的状态不出现。"""
    now = time.time() if now is None else float(now)
    by_state: dict = {}
    for rec in load_tickets(path).values():
        state = str(rec.get("state") or "open")
        item = {k: rec.get(k) for k in SUMMARY_FIELDS}
        ts = rec.get("ts_epoch")
        item["age_s"] = int(now - float(ts)) if isinstance(ts, (int, float)) and not isinstance(ts, bool) else None
        by_state.setdefault(state, []).append(item)
    for items in by_state.values():
        items.sort(key=lambda r: (r.get("ts") or "", r.get("ticket_id") or ""))
    return {"counts": {s: len(v) for s, v in by_state.items()}, "by_state": by_state,
            "total": sum(len(v) for v in by_state.values())}


def transition(ticket_id: str, to: str, path=None, actor: str = "", note: str = "", extra: dict | None = None,
               now: float | None = None, as_dispatcher: bool = False) -> tuple:
    """把一张票转到 to：锁内读当前状态 → 查白名单 → 追加一行 → 写后复核。返回 (ok, 说明)；ok 时说明=原状态。
    什么都不写的情况：票不存在 / to 不是状态 / 非法转移 / 非 dispatcher 判 dead。"""
    if to not in STATES:
        return False, f"未知状态 {to}"
    p = tickets_path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    lock_path = p.with_name(p.name + ".lock")
    now = time.time() if now is None else float(now)
    try:
        f = lock_path.open("a")
    except Exception as e:  # noqa: BLE001 — 锁文件开不了就不转移（宁可不动，不可双写）
        return False, f"锁文件开不了: {type(e).__name__}"
    try:
        if fcntl is not None:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        rec = load_tickets(path=str(p)).get(ticket_id)
        if not rec:
            return False, "不存在"
        cur = str(rec.get("state") or "open")
        if to == "dead" and not as_dispatcher:
            return False, "dead 只由 dispatcher 判"
        if to not in VALID_TRANSITIONS.get(cur, set()):
            return False, f"状态是 {cur}，不能转到 {to}"
        row = {"ticket_id": ticket_id, "state": to, STATE_AT[to]: now, "at": now_iso(), "actor": actor}
        if note:
            row["note"] = note
        if extra:
            row.update(extra)
        append_ticket(row, path=str(p))
        back = load_tickets(path=str(p)).get(ticket_id) or {}
        if back.get("state") != to:   # 写后复核：锁内本不该发生，发生了以盘上为准
            return False, f"写后复核发现状态是 {back.get('state')}"
        return True, cur
    finally:
        if fcntl is not None:
            with contextlib.suppress(OSError):
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)
        f.close()
