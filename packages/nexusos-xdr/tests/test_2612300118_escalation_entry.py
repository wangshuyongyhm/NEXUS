"""任务 2612300122 · 2.0 上报入口 + 路由 + ticket 台账（进程内，全部替身）。

  ① 定档四分支只来自 authorization_chain：loop / task / peer / none 各出一张票，tier 与 target 等于链的返回（peer 由 _least_busy 选人）；
     具名主控：广播落进 pending 就算送达，没落进（200 但 routed 为空）就直写它的 B-mode pending；none 走邮件即时单发 + 呈报事件
  ② 红线：queue_approval 即时单发 + 呈报事件，不广播；tier / target 如实；mail.immediate 是单一真源
  ③ 台账折叠：同票多行后者覆盖、坏行与没编号的行跳过
  ④ 状态机：非法转移拒绝、dead 只认 dispatcher；合法链全通
  ⑤ CLI：--status 按状态分组 / 单票详情；--ack / --resolve 全链；出票命令行解析；用法错误退 2
全部替身：临时台账、临时 pending 目录、假授权链三层数据、假总线、假摘要池；不连总线、不发邮件、不读真实台账。
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from nexusos_xdr import approval_router as ar
from nexusos_xdr import escalation as esc
from nexusos_xdr import escalation_ledger as ledger
from nexusos_xdr.hooks import sensitive_ops as so

TASK_OC = ("xdr-oc-1", {"caller": "zcode", "task_path": "", "status": "RUNNING"})


class World:
    """临时世界：台账、pending 目录、授权链三层数据、总线广播、摘要池、呈报事件都可注入、都可查。"""

    def __init__(self, tmp_path, monkeypatch):
        self.tickets = tmp_path / "tickets.jsonl"
        self.pending_dir = tmp_path / "zcode"
        monkeypatch.setenv("NEXUS_ESCALATION_TICKETS_FILE", str(self.tickets))
        monkeypatch.setenv("NEXUS_ZCODE_STATE_DIR", str(self.pending_dir))
        monkeypatch.setenv("NEXUS_APPROVAL_BUS_BASE", "http://127.0.0.1:1")
        monkeypatch.setenv("NEXUS_SENSITIVE_ALERT_URL", "http://127.0.0.1:1/session/broadcast")
        self.auths, self.tasks, self.orchestrators = [], {}, []
        self.bus_ok, self.routed_as_target = True, True
        self.posts, self.mails, self.events = [], [], []
        monkeypatch.setattr(so, "load_running_loop_auths", lambda vault=None: list(self.auths))
        monkeypatch.setattr(so, "parse_preauth",
                            lambda text, cfg=None, now=None, why=None: {"rules": ["escalation"], "executors": ["omp"]})
        monkeypatch.setattr(so, "vault_root", lambda: tmp_path)
        monkeypatch.setattr(so, "_current_task_record", lambda agent: self.tasks.get(agent))
        monkeypatch.setattr(so, "load_requests", lambda cfg=None, path=None: {})
        monkeypatch.setattr(ar, "online_orchestrators", lambda now=None, events=None: list(self.orchestrators))
        monkeypatch.setattr(esc, "_post_broadcast", self._post)
        fake_np = type("_NP", (), {})()
        fake_np.queue_approval = lambda title, body, req, rule, immediate=False, now=None: (
            self.mails.append({"req": req, "rule": rule, "immediate": immediate, "title": title}) or "sent 1")
        monkeypatch.setattr(ar, "_np", lambda: fake_np)
        monkeypatch.setattr("nexusos_xdr.session_state.emit_system_event", self._emit)
        loop_dir = tmp_path / "task" / "loop-x"
        loop_dir.mkdir(parents=True)
        (loop_dir / "LOOP.md").write_text("---\norchestrator: zcode2\n---\n", encoding="utf-8")

    def _post(self, message, target):
        self.posts.append({"target": target, "message": message})
        routed = [target] if self.bus_ok and self.routed_as_target else []
        return {"ok": self.bus_ok, "routed": routed, "detail": f"ok routed={routed}" if self.bus_ok else "err URLError"}

    def _emit(self, agent, event_type, detail="", target="", extra=None, dedup=False):
        self.events.append({"agent": agent, "type": event_type, "detail": detail, "target": target})
        return True

    def pending_lines(self, agent="zcode"):
        p = self.pending_dir / f"nexus-broadcast-pending{agent.removeprefix('zcode')}.jsonl"
        return [json.loads(line) for line in p.read_text(encoding="utf-8").splitlines() if line.strip()]


def spy_chain(monkeypatch):
    """把 authorization_chain 包一层记账：返回 calls，每项 (申请人, 链给的 tier)。"""
    real, calls = ar.authorization_chain, []

    def spy(rec, cfg, **kw):
        out = real(rec, cfg, **kw)
        calls.append((rec["agent"], out["tier"]))
        return out

    monkeypatch.setattr(ar, "authorization_chain", spy)
    return calls


def seed_three_layers(w):
    w.auths = [{"loop_id": "2612300118", "file": "task/loop-x/LOOP.md", "line_no": 7,
                "text": "预授权: 规则=escalation 执行者=omp 窗口=12"}]
    w.tasks["oc"] = TASK_OC
    w.orchestrators = [{"agent": "zcode", "status": "idle"}, {"agent": "zcode2", "status": "working"},
                       {"agent": "zcode3", "status": "idle"}]


# ── ① 定档四分支 + 触达 ───────────────────────────────────────────────────────

def test_tier_four_branches_come_from_authorization_chain(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    seed_three_layers(w)
    calls = spy_chain(monkeypatch)
    cfg = esc._cfg()                                   # 真路由表：五个类型都在、缺省非红线、邮件即时
    assert set(cfg["escalation"]["types"]) == set(esc.TYPES) and cfg["mail"]["immediate"] is True
    a = esc.escalate("need_decision", "卡在 X", "omp", loop_id="2612300118")
    b = esc.escalate("stall_alert", "停 40 分钟", "oc")
    c = esc.escalate("req_blocked", "REQ-1 被拦", "zcode3")
    d = esc.escalate("custom", "没人管", "kimi")
    assert [(t["tier"], t["target"]) for t in (a, b, c, d)] == [("loop", "zcode2"), ("task", "zcode"), ("peer", "zcode"), ("none", "user")]
    assert calls == [("omp", "loop"), ("oc", "task"), ("zcode3", "peer"), ("kimi", "none")]   # 四次定档都出自链
    # 具名主控：三张都点名广播、总线落进 pending、不再直写；正文带 @主控 与确认/结票命令
    assert [p["target"] for p in w.posts] == ["zcode2", "zcode", "zcode"]
    assert w.posts[0]["message"].startswith("@zcode2 [escalation need_decision] " + a["ticket_id"])
    assert "--ack " + a["ticket_id"] in w.posts[0]["message"] and "--resolve " + a["ticket_id"] in w.posts[0]["message"]
    assert all(t["channel"] == "broadcast" and t["delivered"] and t["state"] == "delivered" for t in (a, b, c))
    assert ledger.get_ticket(a["ticket_id"])["state"] == "delivered" and not list(w.pending_dir.glob("*.jsonl"))
    # none：邮件即时单发 + 呈报事件，不广播
    assert w.mails == [{"req": d["ticket_id"], "rule": "escalation", "immediate": True, "title": w.mails[0]["title"]}]
    assert d["channel"] == "mail" and d["delivered"] and w.events[0]["type"] == "escalation_user"
    assert w.events[0]["target"] == d["ticket_id"] and ledger.get_ticket(d["ticket_id"])["queue_user_at"]
    # 总线 200 但没把它落进 pending（没 on_mention 的主控）→ 直写它的 B-mode pending，同一条话
    w.routed_as_target = False
    e = esc.escalate("stall_alert", "总线没路由", "oc")
    assert e["channel"] == "bmode" and e["delivered"] and w.posts[-1]["target"] == "zcode"
    last = w.pending_lines("zcode")[-1]
    assert (last["message"], last["msg_type"], last["from"]) == (w.posts[-1]["message"], "alert", "escalation")
    assert set(last) == {"ts", "from", "message", "msg_type"}
    # 总线请求失败也直写；总线与直写都不成才留在 routed（delivered=False）
    w.bus_ok = False
    f = esc.escalate("stall_alert", "总线挂了", "oc")
    assert f["channel"] == "bmode" and f["delivered"]
    monkeypatch.setattr(esc, "_append_bmode", lambda message, path, now: "err OSError")
    g = esc.escalate("stall_alert", "全挂", "oc")
    assert (g["delivered"], g["state"], g["channel"]) == (False, "routed", "none")
    got = ledger.get_ticket(g["ticket_id"])
    assert got["delivered"] is False and got["deliver_detail"].endswith("bmode err OSError")


# ── ② 红线 → 用户即时单发 ─────────────────────────────────────────────────────

def test_redline_goes_to_user_mail_immediately(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.tasks["oc"] = TASK_OC
    cfg = esc._cfg()
    cfg["escalation"]["types"]["req_blocked"]["redline"] = True
    out = esc.escalate("req_blocked", "REQ-9 被拦", "oc", cfg=cfg)
    assert (out["tier"], out["target"], out["delivered"], out["channel"]) == ("task", "user", True, "mail")   # tier / target 如实
    assert w.posts == []
    assert [(m["req"], m["rule"], m["immediate"]) for m in w.mails] == [(out["ticket_id"], "escalation", True)]
    assert w.events[0]["type"] == "escalation_user"
    rec = ledger.get_ticket(out["ticket_id"])
    assert (rec["state"], rec["redline"], rec["target"]) == ("delivered", True, "user")
    cfg["mail"]["immediate"] = False                     # 表是单一真源：关掉即时就只进池
    esc.escalate("req_blocked", "REQ-10", "oc", cfg=cfg)
    assert w.mails[-1]["immediate"] is False


# ── ③ 台账折叠 ───────────────────────────────────────────────────────────────

def test_ledger_folds_appends_and_skips_bad_lines(tmp_path):
    p = tmp_path / "tickets.jsonl"
    ledger.append_ticket({"ticket_id": "ESC-1", "state": "open", "content": "a", "note": ""}, path=p)
    p.write_text(p.read_text(encoding="utf-8") + "{not json\n\n" + json.dumps({"state": "routed"}) + "\n", encoding="utf-8")
    ledger.append_ticket({"ticket_id": "ESC-1", "state": "routed"}, path=p)
    ledger.append_ticket({"ticket_id": "ESC-2", "state": "open"}, path=p)
    ledger.append_ticket({"ticket_id": "ESC-1", "note": "n"}, path=p)
    got = ledger.load_tickets(path=p)
    assert set(got) == {"ESC-1", "ESC-2"}
    assert got["ESC-1"] == {"ticket_id": "ESC-1", "state": "routed", "content": "a", "note": "n"}
    assert ledger.load_tickets(path=tmp_path / "missing.jsonl") == {}
    view = ledger.tickets_by_state(path=p)
    assert view["counts"] == {"routed": 1, "open": 1} and view["total"] == 2
    assert [r["ticket_id"] for r in view["by_state"]["open"]] == ["ESC-2"]
    tid = ledger.new_ticket_id()
    assert tid.startswith("ESC-") and len(tid) == 12 and tid != ledger.new_ticket_id()


# ── ④ 状态机 ─────────────────────────────────────────────────────────────────

def test_state_machine_rejects_illegal_transitions(tmp_path):
    p = tmp_path / "tickets.jsonl"

    def new():
        tid = ledger.new_ticket_id()
        ledger.append_ticket({"ticket_id": tid, "state": "open"}, path=p)
        return tid

    t = new()
    assert ledger.transition(t, "acknowledged", path=p) == (False, "状态是 open，不能转到 acknowledged")
    assert ledger.transition(t, "resolved", path=p)[0] is False
    assert ledger.transition(t, "dead", path=p) == (False, "dead 只由 dispatcher 判")
    assert ledger.transition(t, "routed", path=p) == (True, "open")
    assert ledger.transition(t, "resolved", path=p) == (False, "状态是 routed，不能转到 resolved")     # 不能跳过送达
    assert ledger.transition(t, "delivered", path=p) == (True, "routed")
    assert ledger.transition(t, "resolved", path=p) == (False, "状态是 delivered，不能转到 resolved")  # 没确认收到不能结票
    assert ledger.transition(t, "escalated", path=p, extra={"nudges": 1}) == (True, "delivered")      # 任意前置态可升
    assert ledger.transition(t, "resolved", path=p)[0] is False                                       # escalated 不能直接结票
    assert ledger.transition(t, "delivered", path=p) == (True, "escalated")
    assert ledger.transition(t, "acknowledged", path=p, actor="zcode") == (True, "delivered")
    assert ledger.transition(t, "resolved", path=p, note="看过了", actor="user") == (True, "acknowledged")
    rec = ledger.get_ticket(t, path=p)
    assert (rec["state"], rec["nudges"], rec["note"], rec["actor"]) == ("resolved", 1, "看过了", "user")
    assert {"routed_at", "delivered_at", "escalated_at", "ack_at", "resolved_at"} <= set(rec)
    assert ledger.transition(t, "dead", path=p, as_dispatcher=True) == (True, "resolved")              # 任意态 → dead，只有 dispatcher
    assert ledger.transition(t, "dead", path=p, as_dispatcher=True) == (False, "状态是 dead，不能转到 dead")
    assert ledger.transition("ESC-nope", "routed", path=p) == (False, "不存在")
    assert ledger.transition(new(), "finished", path=p) == (False, "未知状态 finished")
    t2 = new()
    before = len(p.read_text(encoding="utf-8").splitlines())
    assert ledger.transition(t2, "resolved", path=p)[0] is False and ledger.transition(t2, "dead", path=p)[0] is False
    assert len(p.read_text(encoding="utf-8").splitlines()) == before                                # 被拒的转移什么都不写


# ── ⑤ CLI：--status 分组 / 详情 + --ack / --resolve 全链 ─────────────────────

def test_cli_status_groups_then_ack_resolve_chain(tmp_path, monkeypatch, capsys):
    w = World(tmp_path, monkeypatch)
    w.tasks["oc"] = TASK_OC
    a = esc.escalate("status_report", "一切正常", "oc")                 # task → 广播落 pending → delivered
    real_bmode = esc._append_bmode
    monkeypatch.setattr(esc, "_append_bmode", lambda message, path, now: "err OSError")
    w.bus_ok = False
    b = esc.escalate("stall_alert", "停了", "oc")                        # 总线挂、直写也挂 → 留在 routed
    assert b["state"] == "routed"
    monkeypatch.setattr(esc, "_append_bmode", real_bmode)
    w.bus_ok = True
    c = esc.escalate("status_report", "第二张", "oc")
    assert esc.main(["--ack", c["ticket_id"]]) == 0
    assert json.loads(capsys.readouterr().out) == {"ok": True, "ticket_id": c["ticket_id"], "state": "acknowledged",
                                                   "from_state": "delivered", "error": ""}
    assert esc.main(["--status"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["counts"] == {"delivered": 1, "routed": 1, "acknowledged": 1} and out["total"] == 3
    assert [r["ticket_id"] for r in out["by_state"]["routed"]] == [b["ticket_id"]]
    summary = out["by_state"]["delivered"][0]
    assert {"ticket_id", "from", "type", "tier", "target", "age_s"} <= set(summary) and "content" not in summary
    assert esc.main(["--status", a["ticket_id"]]) == 0
    one = json.loads(capsys.readouterr().out)
    assert (one["content"], one["deliver_channel"], one["target"]) == ("一切正常", "broadcast", "zcode")
    # --resolve：没确认收到不能结票（退 1，带原因）→ --ack → --resolve 带备注
    assert esc.main(["--resolve", a["ticket_id"], "看过了"]) == 1
    assert json.loads(capsys.readouterr().out)["error"] == "状态是 delivered，不能转到 resolved"
    assert esc.main(["--ack", a["ticket_id"]]) == 0 and esc.main(["--resolve", a["ticket_id"], "看过了"]) == 0
    capsys.readouterr()                                                            # 上面两次调用各打了一行，先清掉再读下一条
    done = ledger.get_ticket(a["ticket_id"])
    assert (done["state"], done["note"]) == ("resolved", "看过了")
    # 出票命令行：位置参数 + 选项；--from 缺省取 NEXUS_AGENT
    monkeypatch.setenv("NEXUS_AGENT", "oc")
    assert esc.main(["custom", "命令行出票", "--loop", "L1", "--task", "T1"]) == 0
    line = json.loads(capsys.readouterr().out)
    rec = ledger.get_ticket(line["ticket_id"])
    assert (rec["from"], rec["loop_id"], rec["task_id"], rec["tier"], rec["target"]) == ("oc", "L1", "T1", "task", "zcode")
    assert {"ticket_id", "tier", "target", "delivered"} <= set(line)
    for bad in (["nope", "x"], ["custom"], ["--status", "a", "b"], ["--status", "ESC-nope"], ["--ack"], ["--resolve"],
                ["--bogus"], []):
        assert esc.main(bad) == 2, bad
        assert json.loads(capsys.readouterr().out)["ok"] is False
