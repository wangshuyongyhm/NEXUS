"""2612300118（任务 2612300123）：升级 dispatcher 线程 + 注入闸动态化。

进程内直调 dispatch_once / resolve_confirm_session：台账、状态文件、会话库、Vault 根、三个出口全部换成临时目录与替身——
不碰真台账、真 LOOP、真广播、真邮件。
"""
import json
import os
import sqlite3
import sys
import threading
from datetime import datetime
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from nexusos_xdr import escalation_dispatcher as esc  # noqa: E402
from nexusos_xdr import master_wake  # noqa: E402

NOW = 1_797_600_000.0
MIN, HOUR = 60.0, 3600.0


def _iso(epoch):
    return datetime.fromtimestamp(epoch).astimezone().isoformat(timespec="seconds")


def _ticket(tid, age, state="delivered", target="zcode", **extra):
    """票的形状照 A 单真台账：ts 是 ISO 串，另有 ts_epoch。age 是建票至今的秒数。"""
    return {"ticket_id": tid, "ts": _iso(NOW - age), "ts_epoch": NOW - age, "from": "kimi", "type": "need_decision",
            "content": "卡在方案选择", "state": state, "target": target, "nudges": 0, **extra}


def _write(path, *records):
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in records), encoding="utf-8")


class Outlets:
    """三个出口的替身：挑同伴 / 点名广播 / 邮件用户，记下每次调用。"""

    def __init__(self, peer="zcode3", alert="ok 200", pool="sent 1"):
        self.peer, self.alert, self.pool = peer, alert, pool
        self.picks, self.tolds, self.mails = [], [], []

    def pick(self, ticket, now):
        self.picks.append(ticket["ticket_id"])
        return self.peer(ticket, now) if callable(self.peer) else self.peer

    def tell(self, ticket, peer, minutes):
        self.tolds.append((ticket["ticket_id"], peer, minutes))
        if callable(self.alert):
            return self.alert(ticket["ticket_id"])
        return self.alert

    def mail(self, ticket, now, minutes):
        self.mails.append((ticket["ticket_id"], minutes))
        return self.pool(ticket["ticket_id"]) if callable(self.pool) else self.pool


@pytest.fixture
def box(tmp_path, monkeypatch):
    ledger = tmp_path / "tickets.jsonl"
    monkeypatch.setenv("NEXUS_ESCALATION_DISPATCHER_STATE", str(tmp_path / "state.json"))
    monkeypatch.setenv("NEXUS_ESCALATION_TICKETS_FILE", str(ledger))
    out = Outlets()
    monkeypatch.setattr(esc, "_pick_peer", out.pick)
    monkeypatch.setattr(esc, "_tell_peer", out.tell)
    monkeypatch.setattr(esc, "_mail_user", out.mail)
    return ledger, out


def test_thread_start_is_idempotent(monkeypatch):
    gate = threading.Event()
    monkeypatch.setattr(esc, "_escalation_loop", gate.wait)
    monkeypatch.setattr(esc, "_escalation_dispatcher_thread", None)
    first = esc.start_escalation_dispatcher_thread()
    try:
        assert esc.start_escalation_dispatcher_thread() is first
        assert first.daemon and first.name == "escalation-dispatcher" and first.is_alive()
    finally:
        gate.set()
        first.join(5)
    assert not first.is_alive()


def test_ladder_reroutes_then_mails_then_marks_dead(box):
    ledger, out = box
    _write(ledger, _ticket("ESC-young", 5 * MIN), _ticket("ESC-peer", 31 * MIN),
           _ticket("ESC-old", 61 * MIN, state="routed"), _ticket("ESC-dead", 25 * HOUR))
    first = esc.dispatch_once(now=NOW, cfg={}, tickets_path=ledger)
    assert first["ESC-dead"] == {"action": "dead"}
    assert first["ESC-peer"] == {"action": "peer", "peer": "zcode3", "delivered": True, "alert": "ok 200"}
    assert first["ESC-old"]["action"] == "peer"                      # 一轮一票一步：先走档 1
    assert "ESC-young" not in first and out.mails == []
    peer = esc._load_tickets_contract(ledger)["ESC-peer"]
    assert (peer["state"], peer["target"], peer["reroute_from"]) == ("delivered", "zcode3", "zcode")
    assert (peer["nudges"], peer["escalated_at"], peer["delivered_at"], peer["delivered"], peer["deliver_detail"]) == (1, NOW, NOW, True, "ok 200")
    assert (peer["deliver_channel"], peer["actor"], peer["at"]) == ("broadcast", "dispatcher", _iso(NOW))
    assert "原给 zcode" in esc.nudge_message(peer, "zcode3", 31) and "--ack ESC-peer" in esc.nudge_message(peer, "zcode3", 31)
    assert esc._load_tickets_contract(ledger)["ESC-dead"]["state"] == "dead"
    second = esc.dispatch_once(now=NOW + esc.ESCALATION_INTERVAL, cfg={}, tickets_path=ledger)
    assert second == {"ESC-old": {"action": "user-mail", "pool": "sent 1"}}
    old = esc._load_tickets_contract(ledger)["ESC-old"]
    assert (old["nudges"], old["deliver_channel"], old["deliver_detail"], old["state"]) == (2, "mail", "sent 1", "delivered")
    assert esc.dispatch_once(now=NOW + 3 * esc.ESCALATION_INTERVAL, cfg={}, tickets_path=ledger) == {}
    assert sorted(out.tolds) == [("ESC-old", "zcode3", 61.0), ("ESC-peer", "zcode3", 31.0)] and out.mails == [("ESC-old", 61.5)]          # 第二轮在 30 秒后：票龄 61.5 分钟
    state = esc.load_state()
    assert state["rounds"] == 3 and state["last_run"] == NOW + 3 * esc.ESCALATION_INTERVAL and state["last_actions"] == {}


def test_each_rung_fires_once_even_when_the_broadcast_fails(box):
    ledger, out = box
    out.alert = lambda tid: "err TimeoutError" if tid == "ESC-quiet" else "ok 200"
    _write(ledger, _ticket("ESC-quiet", 45 * MIN), _ticket("ESC-loud", 70 * MIN))
    for i in range(4):
        esc.dispatch_once(now=NOW + i * esc.ESCALATION_INTERVAL, cfg={}, tickets_path=ledger)
    quiet, loud = esc._load_tickets_contract(ledger)["ESC-quiet"], esc._load_tickets_contract(ledger)["ESC-loud"]
    assert (quiet["state"], quiet["delivered"], quiet["deliver_detail"], quiet["nudges"]) == ("escalated", False, "err TimeoutError", 1)
    assert "escalated_at" in quiet and "delivered_at" not in quiet
    assert (loud["state"], loud["nudges"]) == ("delivered", 2)
    assert [t[0] for t in out.tolds] == ["ESC-loud", "ESC-quiet"] and [m[0] for m in out.mails] == ["ESC-loud"]
    # 广播没发出去的票停在 escalated，仍在盯防之列：到点照样邮件用户
    esc.dispatch_once(now=NOW + 16 * MIN, cfg={}, tickets_path=ledger)
    assert [m[0] for m in out.mails] == ["ESC-loud", "ESC-quiet"] and esc._load_tickets_contract(ledger)["ESC-quiet"]["nudges"] == 2


def test_no_peer_or_user_targeted_ticket_skips_rung_one_but_still_mails(box):
    ledger, out = box
    out.peer = None
    _write(ledger, _ticket("ESC-lonely", 35 * MIN), _ticket("ESC-user", 70 * MIN, target="user"))
    done = esc.dispatch_once(now=NOW, cfg={}, tickets_path=ledger)
    assert done == {"ESC-lonely": {"action": "peer-skip"}, "ESC-user": {"action": "peer-skip"}}
    assert out.picks == ["ESC-lonely"] and out.tolds == []     # 路由给用户的票连挑都不挑
    lonely, user = esc._load_tickets_contract(ledger)["ESC-lonely"], esc._load_tickets_contract(ledger)["ESC-user"]
    assert (lonely["state"], user["state"], lonely["nudges"], user["nudges"]) == ("delivered", "delivered", 1, 1)
    assert (lonely["note"], user["note"]) == ("dispatcher：没有在线可换的同伴，档 1 跳过", "dispatcher：路由给用户的票不换路，档 1 跳过")
    done = esc.dispatch_once(now=NOW + esc.ESCALATION_INTERVAL, cfg={}, tickets_path=ledger)
    assert done == {"ESC-user": {"action": "user-mail", "pool": "sent 1"}}


def test_ticket_acked_mid_round_is_left_alone(box):
    ledger, out = box
    _write(ledger, _ticket("ESC-race", 40 * MIN))

    def ack_then_pick(ticket, now):
        with ledger.open("a", encoding="utf-8") as f:             # 读台账之后、落账之前，上报方确认了
            f.write(json.dumps({"ticket_id": "ESC-race", "state": "acknowledged", "ack_at": NOW}) + "\n")
        return "zcode3"

    out.peer = ack_then_pick
    assert esc.dispatch_once(now=NOW, cfg={}, tickets_path=ledger) == {}
    assert out.tolds == [] and out.mails == []
    race = esc._load_tickets_contract(ledger)["ESC-race"]
    assert (race["state"], race["ack_at"], race["nudges"]) == ("acknowledged", NOW, 0)


def test_only_watched_states_with_readable_ts_are_touched(box):
    ledger, out = box
    _write(ledger, _ticket("ESC-ack", 70 * MIN, state="acknowledged"), _ticket("ESC-res", 70 * MIN, state="resolved"),
           _ticket("ESC-open", 70 * MIN, state="open"), {**_ticket("ESC-bad", 0), "ts": "昨天", "ts_epoch": "昨天"})
    assert esc.dispatch_once(now=NOW, cfg={}, tickets_path=ledger) == {}
    assert out.picks == []


def test_one_failing_ticket_does_not_stop_the_others(box):
    ledger, out = box

    def boom(tid):
        if tid == "ESC-a":
            raise RuntimeError("总线不可达")
        return "ok 200"

    out.alert = boom
    _write(ledger, _ticket("ESC-a", 40 * MIN), _ticket("ESC-b", 40 * MIN))
    done = esc.dispatch_once(now=NOW, cfg={}, tickets_path=ledger)
    assert done["ESC-a"] == {"action": "error", "error": "RuntimeError: 总线不可达"}
    assert done["ESC-b"]["action"] == "peer" and out.tolds[-1][0] == "ESC-b"


def test_contract_stubs_fold_lines_skip_bad_ones_and_tolerate_a_missing_file(tmp_path):
    ledger = tmp_path / "tickets.jsonl"
    assert esc._load_tickets_contract(ledger) == {}
    _write(ledger, {"ticket_id": "ESC-a", "ts": 1, "state": "routed", "target": "zcode", "nudges": 0},
           {"ticket_id": "ESC-b", "ts": 2, "state": "delivered"})
    with ledger.open("a", encoding="utf-8") as f:
        f.write("{not json\n\n[1, 2]\n" + json.dumps({"ticket_id": "ESC-a", "state": "delivered", "nudges": 1}) + "\n")
    assert esc._load_tickets_contract(ledger) == {
        "ESC-a": {"ticket_id": "ESC-a", "ts": 1, "state": "delivered", "target": "zcode", "nudges": 1},
        "ESC-b": {"ticket_id": "ESC-b", "ts": 2, "state": "delivered"}}
    delivered = lambda cur: cur.get("state") == "delivered"  # noqa: E731
    assert esc._append_ticket_contract({"ticket_id": "ESC-b", "state": "escalated"}, ledger, expect=delivered) is True
    assert esc._append_ticket_contract({"ticket_id": "ESC-b", "state": "dead"}, ledger, expect=delivered) is False
    assert esc._load_tickets_contract(ledger)["ESC-b"]["state"] == "escalated"
    assert (tmp_path / "tickets.jsonl.lock").is_file()
    assert esc._transfer("ESC-b", "dead", ledger, note="判死", extra={"nudges": 7}, now=NOW, expect=delivered) is False   # 已不是 delivered
    assert esc._transfer("ESC-b", "dead", ledger, note="判死", extra={"nudges": 7}, now=NOW, expect=lambda cur: cur.get("state") == "escalated")
    dead = esc._load_tickets_contract(ledger)["ESC-b"]
    assert (dead["state"], dead["dead_at"], dead["at"], dead["actor"], dead["note"], dead["nudges"]) == (
        "dead", NOW, _iso(NOW), "dispatcher", "判死", 7)


def test_contract_stubs_interoperate_with_the_real_ledger(box):
    """A 单台账已就位时：桩读法与真读法结果一致，dispatcher 追加的行真台账 --status / --ack 都认。"""
    ledger_mod = pytest.importorskip("nexusos_xdr.escalation_ledger", reason="A 单台账未就位")
    ledger, out = box
    tid = ledger_mod.new_ticket_id()
    ledger_mod.append_ticket({"ticket_id": tid, "ts": ledger_mod.now_iso(), "ts_epoch": NOW - 40 * MIN, "from": "kimi",
                              "type": "need_decision", "content": "卡在方案选择", "tier": "peer", "target": "zcode",
                              "state": "open", "nudges": 0, "note": ""}, path=str(ledger))
    assert ledger_mod.transition(tid, "routed", path=str(ledger), actor="escalation")[0]
    assert ledger_mod.transition(tid, "delivered", path=str(ledger), actor="escalation", extra={"delivered": True})[0]
    assert esc._load_tickets_contract(ledger) == ledger_mod.load_tickets(str(ledger))
    assert esc.dispatch_once(now=NOW, cfg={}, tickets_path=ledger) == {
        tid: {"action": "peer", "peer": "zcode3", "delivered": True, "alert": "ok 200"}}
    real = ledger_mod.get_ticket(tid, path=str(ledger))
    assert (real["state"], real["target"], real["nudges"], real["reroute_from"], real["actor"]) == ("delivered", "zcode3", 1, "zcode", "dispatcher")
    assert ledger_mod.tickets_by_state(str(ledger), now=NOW)["counts"] == {"delivered": 1}
    assert ledger_mod.transition(tid, "acknowledged", path=str(ledger), actor="zcode3")[0]      # 新同伴用真 --ack 确认
    assert esc.dispatch_once(now=NOW + HOUR, cfg={}, tickets_path=ledger) == {}                 # 确认过的票不再动


def test_escalated_ticket_can_be_acknowledged_by_hand(box):
    """裁决③：换同伴广播没发出去的票停在 escalated，同伴仍可直接 --ack（台账白名单已放开）。"""
    ledger_mod = pytest.importorskip("nexusos_xdr.escalation_ledger", reason="A 单台账未就位")
    ledger, out = box
    out.alert = lambda tid: "err TimeoutError"
    tid = ledger_mod.new_ticket_id()
    ledger_mod.append_ticket({"ticket_id": tid, "ts": ledger_mod.now_iso(), "ts_epoch": NOW - 40 * MIN, "from": "kimi",
                              "type": "need_decision", "content": "卡在方案选择", "tier": "peer", "target": "zcode",
                              "state": "open", "nudges": 0, "note": ""}, path=str(ledger))
    assert ledger_mod.transition(tid, "routed", path=str(ledger), actor="escalation")[0]
    assert ledger_mod.transition(tid, "delivered", path=str(ledger), actor="escalation", extra={"delivered": True})[0]
    esc.dispatch_once(now=NOW, cfg={}, tickets_path=ledger)
    stuck = ledger_mod.get_ticket(tid, path=str(ledger))
    assert (stuck["state"], stuck["delivered"]) == ("escalated", False)
    assert ledger_mod.transition(tid, "acknowledged", path=str(ledger), actor="zcode3") == (True, "escalated")
    assert esc.dispatch_once(now=NOW + HOUR, cfg={}, tickets_path=ledger) == {}


def test_thresholds_default_when_routing_table_missing_and_override_when_given(tmp_path, monkeypatch):
    missing = tmp_path / "escalation-routing.yaml"
    monkeypatch.setenv("NEXUS_ESCALATION_ROUTING_YAML", str(missing))
    assert esc._cfg(missing) == {} and esc.nudges_cfg() == esc.DEFAULT_NUDGES
    assert esc.nudges_cfg({"escalation": {"nudges": {"peer_after_min": 5, "user_after_min": -1, "dead_after_hours": "x"}}}) == {
        "peer_after_min": 5.0, "user_after_min": 60.0, "dead_after_hours": 24.0}
    missing.write_text("escalation:\n  nudges: {peer_after_min: 10, user_after_min: 20, dead_after_hours: 3}\n", encoding="utf-8")
    assert esc.nudges_cfg(esc._cfg(missing)) == {"peer_after_min": 10.0, "user_after_min": 20.0, "dead_after_hours": 3.0}

