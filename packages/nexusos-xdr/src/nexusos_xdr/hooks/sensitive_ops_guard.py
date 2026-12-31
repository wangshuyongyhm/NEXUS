#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""sensitive_ops_guard.py — PreToolUse：敏感操作拦截 + 带编号的邮件询问（Task 2611230846）。

挂在 ZCode 的 Bash 组与 Edit|Write 组末尾，对每次工具调用做三选一：
  普通操作 → 什么都不做（零输出、零痕迹、退出码 0）
  log 类   → 记一行 auto，放行
  ask/deny → 拦下；ask 会生成申请编号并发邮件请用户决定
批次（任务 2612111840）：规则配置里有 batch 段才开。已批准的批次范围内放行并留审计记录；
同指纹最近被用户拒绝过的操作，批次放不了行——用户明确的拒绝优先（任务 2612111844）。
落在某个有效批次里却被拦下的操作，申请记录带批次号，邮件里讲清批次并给出整批批准的照抄行。
没有批次时，放行与询问的结果、写下的申请记录字段都与从前相同。
规则全在 nexusos_xdr/etc/sensitive-ops.yaml，本文件不写死任何业务规则。

绝不拦 Agent 之间的日常协作：广播、点名、派单、回调、commit 都不在任何规则里。
外发（邮件/事件/门禁）全部限时且失败不影响拦截结果；dryrun 下一律不外发。
拦截先返回、外发放后面（任务 2612130227）：提问路径写完登记行就返回拦截，邮件、总线事件、门禁留痕与外发行
交给一个脱离的子进程（入口 run_outbound，命令行只带申请号；台账路径由它自己按配置算）。提问邮件有开关：环境变量
NEXUS_SENSITIVE_ASK_MAIL（0 关、1 开）压过配置 notify.ask_mail（缺省开）；台账与总线事件照常。
邮件是兜底通道（任务 2612181211，用户 2026-12-21 00:25 定向「改成你觉得不能你批的再给我发邮件」）：配置
notify.ask_mail_policy 缺省 fallback——外发子进程发邮件前先查总线在场，有在线主控（角色 orchestrator、10 分钟内有心跳）
就只走总线事件，没有才发邮件；写 always 是从前的行为。查在场只在子进程里做，钩子进程不等它。
"""
import json
import os
import subprocess
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # 同目录 sensitive_ops.py（三处同步）
import sensitive_ops as so  # noqa: E402

MAIL_TIMEOUT, EVENT_TIMEOUT, GATE_TIMEOUT = 5, 3, 5


def _resolve_identity(stdin_data: dict) -> tuple:
    """(实例名, 命中来源)。取法与 broadcast_guard 一致：环境变量 > 会话映射表 > 缺省 zcode。"""
    injected = os.environ.get("NEXUS_ZCODE_AGENT_NAME")
    if injected:
        return injected, "env"
    try:
        rows = (Path.home() / ".zcode" / "nexus-session-map.tsv").read_text(encoding="utf-8").splitlines()
    except OSError:
        rows = []
    for session, source in ((str(stdin_data.get("session_id") or "").strip(), "stdin"),
                            (os.environ.get("CLAUDE_SESSION_ID", "").strip(), "env_session")):
        if not session:
            continue
        for line in rows:
            sid, _, name = line.partition("\t")
            if sid == session and name.strip():
                return name.strip(), source
    return "zcode", "default"


def _mask(text: str, limit: int = 200) -> str:
    """命令/路径打码：家目录换 ~，超长截断。邮件正文里不出现完整绝对路径。"""
    s = str(text or "").replace(str(Path.home()), "~")
    return s if len(s) <= limit else s[:limit] + "…"


def _find_rule(cfg, rid: str):
    """按规则号在配置的 rules 里找那条规则；找不到返回 None（调用方退回旧说法，不报错）。"""
    for rule in (cfg or {}).get("rules") or []:
        if isinstance(rule, dict) and rule.get("id") == rid:
            return rule
    return None


def _quote_lines(text: str) -> str:
    """命令或路径逐行加行首记号「│ 」。

    记号不是空白，这是有意的：回信解析允许行首有空白，光靠缩进挡不住。
    多行命令里若有一行恰好以 APPROVE 或 REJECT 开头（比如往文件里写内容的命令），
    不加记号，这封邮件的正文里就带着一行能被解析成决定的话。
    """
    return "\n".join("│ " + line for line in str(text or "").splitlines())


def _build_mail(agent: str, rid: str, rule, req: str, text: str, batch=None) -> tuple:
    """拼「需你决定」邮件的主题与正文。纯函数：不读文件、不外发、不改任何状态。

    batch（任务 2612111840）：这一条所属的批次记录，没有就不传——不传时主题与正文
    和从前逐字相同。传了就在正文里加一段批次说明（号、理由、范围、到什么时候）和两行
    可以照抄的整批决定。照抄的行行首照旧是「·」：邮件自己不能批准自己。

    正文讲四件事（Task 2611270068，用户原话「看不懂应该回什么」）：
    谁想做什么、为什么要问你、怎么回复、不回复会怎样。
    规则的中文短名与「为什么要问」取自规则文件里那条规则的 name 与 why；
    取不到就退回「命中敏感规则 某某」，不因为缺字段而报错。

    给人照抄的两行，行首是「·」而不是 APPROVE 或 REJECT：回信解析只认行首的决定词
    （email_inbound.parse_req_decisions）。行首若是它们，这封邮件一旦被当成回信，
    就等于邮件自己批准了自己。中文同理：2611270087 起「同意 / 批准 / 拒绝 / 不同意」
    写在行首也算决定（且行里必须带申请编号），所以中文那行也写在「·」后面。
    有测试把整封邮件（正文加页脚）喂回解析函数，必须解析不出任何决定。
    """
    rule = rule if isinstance(rule, dict) else {}
    name = str(rule.get("name") or "").strip() or rid
    why = str(rule.get("why") or "").strip() or f"命中敏感规则 {rid}"
    subject = f"[需你决定] {req} · {name} · {agent}"
    # 2612111840：批次说明、照抄行、结尾那一句。没有批次时三段都是空串。
    batch_part = batch_lines = batch_tail = ""
    bid = str(batch.get("batch_id") or "") if isinstance(batch, dict) else ""
    if bid:
        scope = "、".join(str(p) for p in (batch.get("paths") or []))
        batch_part = (
            f"\n"
            f"【这一条属于批次 {bid}】\n"
            f"{agent} 事先声明过一批改动（批次 {bid}），这次被拦下的操作落在这一批的范围里。\n"
            f"批次的理由：{batch.get('reason') or '（没写）'}\n"
            f"范围：{scope}\n"
            f"到 {batch.get('expires_at')} 为止，过期后批次自动失效。\n")
        batch_lines = (
            f"· 批准批次 {bid}\n"
            f"· 拒绝批次 {bid}\n")
        batch_tail = (
            f"\n整批批准之后，同一批次范围内的后续操作在有效期内不再逐条问，每一次都会留审计记录。")
    body = (
        f"【谁想做什么】\n"
        f"{agent} 想做下面这件事，被拦下了，等你一句话：\n"
        f"{_quote_lines(_mask(text))}\n"
        f"\n"
        f"【为什么要问你】\n"
        f"这类操作属于「{name}」——{why}\n"
        f"看不懂没关系：拿不准就拒绝，Agent 会换个做法再来问你。\n"
        f"{batch_part}"
        f"\n"
        f"【怎么回复】（直接回复这封邮件，正文里照抄一整行，编号别改）\n"
        f"· 同意这一次：APPROVE {req}\n"
        f"· 拒绝：REJECT {req}\n"
        f"· 写中文也行：整行写「同意 {req}」或「拒绝 {req}」（中文这两行必须带编号，不带不算决定）\n"
        + (f"这一条属于批次 {bid}，也可以整批决定（照抄时去掉行首的圆点）：\n" if bid else "")
        + f"{batch_lines}"
        f"\n"
        f"【不回复会怎样】\n"
        f"一直拦着，不会自己放行。同意只对这一条命令有效一次。系统约 5 分钟收一次回信。"
        f"{batch_tail}"
    )
    return subject, body


APPROVAL_MAIL_CODE = ("import sys; sys.path.insert(0, sys.argv[1]); import notify_push; "
                      "print(notify_push.queue_approval(sys.argv[2], sys.argv[3], sys.argv[4], sys.argv[5]))")


def _send_approval_mail(title: str, body: str, req: str, rule: str) -> str:
    """审批邮件改走摘要池（任务 2612181233 G 组）：不再 deliver() 即时单发——进 notify_push 的审批池，
    由审批路由器按窗口/静默/即时规则合并发。限时；返回投递结果字符串，失败也只回报不抛出。"""
    try:
        x = str(so.vault_root() / "05-System/自动化脚本/pypi/nexusos-xdr/src/nexusos_xdr")
        r = subprocess.run([sys.executable, "-c", APPROVAL_MAIL_CODE, x, title, body, req, rule],
                           capture_output=True, text=True, timeout=MAIL_TIMEOUT)
        return f"ok rc={r.returncode} {(r.stdout or '').strip()[:24]}"
    except Exception as e:  # silent: 发不出去只回报一句（随返回值写进外发行，给查台账的人看）；本模块没有日志器  # noqa: BLE001
        return f"err {type(e).__name__}"


_EVENT_AGENT = ""      # 2611230863：当前触发方 Agent（handle() 里设置），发事件时用作 agent 名


def _send_event(detail: str) -> str:
    # 2611230863：原来写死 "sensitive-ops"，它不在登记表里，/session/event 身份校验直接 400，
    # 事件从来没进过事件流。改用触发方 Agent 的名字；取不到时退到 "xdr"（在登记表里）。
    who = (_EVENT_AGENT or "").strip() or "xdr"
    try:
        body = json.dumps({"agent": who, "type": "need_decision", "detail": so.safe_text(detail)},
                          ensure_ascii=False).encode()
        req = urllib.request.Request("http://127.0.0.1:19998/session/event", data=body,
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=EVENT_TIMEOUT) as resp:
            return f"ok {resp.status}"
    except Exception as e:  # silent: 发不出去只回报一句（随返回值交给调用方）；本模块没有日志器  # noqa: BLE001
        return f"err {type(e).__name__}"


def _ledger_rule(req_id: str) -> str:
    """申请登记行里的规则名；读不到台账就当没有（门禁会照实报缺）。"""
    try:
        return str((so.load_requests(cfg=so.load_config()).get(req_id) or {}).get("rule") or "")
    except Exception:  # silent: 读不了台账只是少了规则名，留痕照做；本模块没有日志器  # noqa: BLE001
        return ""


def _gate(agent: str, req_id: str) -> str:
    """敏感操作申请的留痕（preferences §356）：走 sensitive_request 场景，只查申请要素；失败只记不拦。

    不再挂在画像代决那条门禁上——那条查的是决策前查没查画像，敏感申请不是画像代决（池 #3161-A）。
    签名不变（既有用例都拿它当替身）；风险等级照旧按不可逆申报，审计读数靠它。
    """
    try:
        engine = so.vault_root() / "05-System/自动化脚本/nexusos_xdr/gate_engine.py"
        ctx = json.dumps({"agent": agent, "risk_level": "high_irreversible",
                          "request_id": req_id, "rule": _ledger_rule(req_id)})
        r = subprocess.run([sys.executable, str(engine), "sensitive_request", ctx],
                           capture_output=True, text=True, timeout=GATE_TIMEOUT)
        passed = '"passed": true' in (r.stdout or "")
        return f"rc={r.returncode} passed={passed}"
    except Exception as e:  # silent: 门禁留痕失败只回报一句（随返回值写进外发行），不拦人；本模块没有日志器  # noqa: BLE001
        return f"err {type(e).__name__}"


ASK_MAIL_ENV = "NEXUS_SENSITIVE_ASK_MAIL"                # 提问邮件的开关：0 关、1 开，压过配置；给单次运行用


def _ask_mail(cfg) -> bool:
    """提问要不要发邮件。环境变量给了（0 关、1 开）就听环境变量的；否则看配置 notify.ask_mail，缺省开（与从前相同）。"""
    env = os.environ.get(ASK_MAIL_ENV, "").strip()
    if env in ("0", "1"):
        return env == "1"
    notify = (cfg or {}).get("notify")
    return bool(notify.get("ask_mail", True)) if isinstance(notify, dict) else True


# 邮件是兜底通道（任务 2612181211，用户 2026-12-21 00:25 定向「很多你批的还在给我发邮件，改成你觉得不能你批的再给我发邮件」）：
# 能由主控批的只走总线事件（监视器会叫醒主控），主控批不了的——深夜不在线、心跳都过了——才发邮件找用户。
PRESENCE_URL = "http://127.0.0.1:19998/session/active"
PRESENCE_URL_ENV = "NEXUS_SENSITIVE_PRESENCE_URL"     # 只改去哪查在场，不是授权开关（与判定模块的事件地址变量同一个用法）
PRESENCE_TIMEOUT = 3
ORCHESTRATOR_FRESH_SECONDS = 600                        # 10 分钟内有心跳才算在线（总线 5 分钟没心跳标 stale，这里留一点余量）


def _mail_mode(cfg) -> str:
    """提问邮件这一次按哪种口径发——只看配置与环境变量，不查总线（钩子进程里只调它）：
    "env 1"（环境变量开，压过一切）、"off"（环境变量关，或 notify.ask_mail 关着：它是总开关，兜底也不发）、
    "on"（notify.ask_mail_policy: always，从前的行为——开着就发）、"fallback"（不写这一项或写了别的值：邮件是兜底通道，发不发看在场）。"""
    env = os.environ.get(ASK_MAIL_ENV, "").strip()
    if env == "1":
        return "env 1"
    if env == "0" or not _ask_mail(cfg):
        return "off"
    notify = (cfg or {}).get("notify")
    policy = str(notify.get("ask_mail_policy") or "").strip().lower() if isinstance(notify, dict) else ""
    return "on" if policy == "always" else "fallback"


def _parse_hb(text):
    """总线登记的 last_heartbeat（ISO 8601）→ 带时区的时刻；读不出返回 None（没带时区的按 UTC）。"""
    try:
        dt = datetime.fromisoformat(str(text).strip().replace("Z", "+00:00"))
    except (TypeError, ValueError):        # silent: 心跳时刻读不出来就当没有心跳——这个主控不算在线，兜底邮件照发，不拦任何东西
        return None
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


def _orchestrator_online() -> tuple:
    """总线上有没有在线的主控：(在不在, 依据)。在线 = 登记的角色是 orchestrator 且 ORCHESTRATOR_FRESH_SECONDS 内有心跳。
    查不到——总线不在、回的不是 JSON——一律按「没有在线主控」：邮件是兜底通道，拿不到主控在场的证据就按没人兜着处理。"""
    url = os.environ.get(PRESENCE_URL_ENV, "").strip() or PRESENCE_URL
    try:
        with urllib.request.urlopen(urllib.request.Request(url), timeout=PRESENCE_TIMEOUT) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception as e:   # silent: 查不到在场就按没有在线主控处理（兜底邮件照发），原因写进依据、随外发行落台账  # noqa: BLE001 查不到在场就按没有在线主控处理（兜底邮件照发），原因写进依据、随外发行落台账
        return False, f"presence err {type(e).__name__}"
    agents = data.get("agents") if isinstance(data, dict) else None
    now, names = datetime.now(timezone.utc), []
    for name, ent in (agents.items() if isinstance(agents, dict) else []):
        if not isinstance(ent, dict) or ent.get("role") != "orchestrator":
            continue
        hb = _parse_hb(ent.get("last_heartbeat"))
        if hb is not None and (now - hb).total_seconds() <= ORCHESTRATOR_FRESH_SECONDS:
            names.append(str(name))
    if names:
        return True, "orchestrator online: " + ",".join(sorted(names))
    return False, "no orchestrator with a fresh heartbeat"


def _ask_mail_plan(cfg) -> tuple:
    """提问邮件这一次发不发、依据是什么：(发不发, 依据)。不发时依据原样记进外发行的 mail 一项（off / orchestrator-online）。
    只有 fallback 口径查总线在场；查这一步自己出了岔子（不该发生）也按没有在线主控——兜底邮件要发得出去。"""
    mode = _mail_mode(cfg)
    if mode != "fallback":
        return mode in ("env 1", "on"), mode
    try:
        online, _basis = _orchestrator_online()
    except Exception as e:   # silent: 查在场这一步自己出了岔子（不该发生）：按没有在线主控处理——兜底邮件照发；原因记进依据  # noqa: BLE001 同上：外发这一步的任何失败都不能让兜底邮件发不出去
        online, _basis = False, f"fallback（查在场出错 {type(e).__name__}）"
    return (not online), ("orchestrator-online" if online else "fallback")


def _spawn_outbound(req: str) -> str:
    """起一个脱离的子进程去做三件外发并写外发行；这里不等它。

    新会话（新进程组）、不继承标准输入输出：它崩了、被掐了，都不影响这里把拦截返回去。
    命令行写死是「本解释器 + 本文件 + __outbound + 申请号」，没有别的地方能改它：
    命令正文与台账路径都不经过参数——子进程自己按配置算台账路径，再读登记行。
    返回 "spawned"（起来了）；没起来返回 "err 类型名"，调用方要如实告诉用户。
    """
    try:
        subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "__outbound", req],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True, close_fds=True)
        return "spawned"
    except Exception as e:  # silent: 本模块没有日志器，只往标准错误说一声；申请已登记，拦截照常返回  # noqa: BLE001
        print(f"[sensitive-ops] 外发子进程没起来（{type(e).__name__}）：申请 {req} 已登记，邮件与事件没有发",
              file=sys.stderr)
        return f"err {type(e).__name__}"


def _spawn_merged(req: str, count: int) -> str:
    """申请合并（任务 2612181216）后起一个脱离的子进程只发一条总线事件；这里不等它。口径同 _spawn_outbound。"""
    try:
        subprocess.Popen([sys.executable, str(Path(__file__).resolve()), "__merged", req, str(count)],
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         start_new_session=True, close_fds=True)
        return "spawned"
    except Exception as e:  # silent: 本模块没有日志器，只往标准错误说一声；合并记录已写，拦截照常返回  # noqa: BLE001 同上：合并事件发不出不影响拦截
        print(f"[sensitive-ops] 合并事件的子进程没起来（{type(e).__name__}）：申请 {req} 的总线事件没有发",
              file=sys.stderr)
        return f"err {type(e).__name__}"


def run_merged(req: str, count: int) -> int:
    """合并事件子进程的入口：按申请号读登记行，发一条总线事件（不发邮件、不过门禁、不写外发行）。"""
    try:
        rec = so.load_requests().get(req) or {}
    except Exception as e:  # silent: 读不了台账就发不出带规则名的事件，只在标准错误留一行  # noqa: BLE001 读不到登记行就没有事件可发，返回 0
        print(f"[sensitive-ops] 读台账失败（{type(e).__name__}）：申请 {req} 的合并事件没有发", file=sys.stderr)
        return 0
    if not rec.get("rule"):
        print(f"[sensitive-ops] 台账里没有申请 {req} 的登记行，合并事件没有发", file=sys.stderr)
        return 0
    global _EVENT_AGENT
    _EVENT_AGENT = str(rec.get("agent") or "xdr")
    _send_event(f"敏感操作并入既有申请 {req}（{rec.get('rule') or ''}）：这是第 {count} 处改动，批准 {req} 一次就放行这 {count} 处")
    return 0


def _attempt(send, *args) -> str:
    """做一件外发：失败只回报一句，不往外抛——一件失败不影响其余两件，也不影响外发行。"""
    try:
        return str(send(*args))
    except Exception as e:  # silent: 失败原因写进外发行的那一项，给查台账的人看  # noqa: BLE001
        return f"err {type(e).__name__}"


def run_outbound(req: str) -> int:
    """外发子进程的入口：按申请号从台账读登记行，发邮件、发总线事件、过门禁留痕，最后写外发行。

    台账路径自己按配置算，与父进程写登记行用的是同一个函数（so.requests_path）。
    读不到登记行、或者这条申请已经发过（登记行里已经有 outbound 一项），就什么都不发、只在标准错误留一行——
    同一个申请号触发多少次都只外发一次。三件外发各自限时；外发行是三件都试过之后才写。
    邮件按 _ask_mail_plan（任务 2612181211）：总开关关着不发、外发行的邮件一项记 off；兜底口径下总线里有在线主控也不发、
    记 orchestrator-online——邮件只在没有在线主控时才发。
    """
    cfg = so.load_config()
    ledger = so.requests_path(cfg)
    try:
        rec = so.load_requests(path=str(ledger)).get(req)
    except Exception as e:  # silent: 读不了台账就当没有登记行，下面统一按「什么都不发」处理  # noqa: BLE001
        print(f"[sensitive-ops] 读台账失败（{type(e).__name__}）：申请 {req} 的外发没有做", file=sys.stderr)
        rec = None
    if not isinstance(rec, dict) or not rec.get("rule"):
        print(f"[sensitive-ops] 台账里没有申请 {req} 的登记行，外发没有做", file=sys.stderr)
        return 0
    if isinstance(rec.get("outbound"), dict):
        print(f"[sensitive-ops] 申请 {req} 的外发已经做过一次，这次不再发", file=sys.stderr)
        return 0
    agent = str(rec.get("agent") or "xdr")
    rid = str(rec.get("rule") or "")
    text = str(rec.get("command") or rec.get("path") or "")
    stamp = so.load_batches().get(str(rec.get("batch_id"))) if rec.get("batch_id") else None
    global _EVENT_AGENT
    _EVENT_AGENT = agent
    subject, body = _build_mail(agent, rid, _find_rule(cfg, rid), req, text, batch=stamp)
    _btag = f"，批次 {stamp['batch_id']}" if stamp else ""
    # 2612181211：邮件是兜底通道——发不发在这个子进程里按总线在场定（_ask_mail_plan），钩子进程不等那一下
    _send, _basis = _ask_mail_plan(cfg)
    outbound = {"mail": _attempt(_send_approval_mail, subject, body, req, rid) if _send else _basis,
                # 2612181233 G 组：审批邮件改进摘要池（_send_approval_mail→notify_push.queue_approval），
                # 由审批路由器按 30min 窗口/深夜静默/prod_ops 即时规则合并发；这里只决定「要不要进池」。
                "event": _attempt(_send_event, f"敏感操作待决定 {req}（{rid}{_btag}）：{_mask(text, 80)}"),
                # 2612181232 E4：同步给主控一条 alert 广播（need_decision 事件只进事件流叫不醒轮询窗的主控；
                # 12-21 实测三次各等 4 分钟）。对象文本先打码再交出去；仍在本出站子进程里发，钩子不等。
                "alert": _attempt(so.post_req_alert, req, rid, agent, _mask(text, 80)),
                "gate": _attempt(_gate, agent, req)}
    so.append_request({"req_id": req, "outbound": outbound, "at": so.now_iso()}, cfg=cfg)
    return 0


def _deny(msg: str) -> str:
    # 出口兜住（任务 2612132156）：规则名、申请编号、正文都可能带上原文，代理区码点换成 U+FFFD，
    # 保证返回的 JSON 字符串一定能按 UTF-8 编码（打印出去不抛）。
    return json.dumps({"hookSpecificOutput": {"hookEventName": "PreToolUse",
                                              "permissionDecision": "deny",
                                              "additionalContext": so.safe_text(msg)}}, ensure_ascii=False)


def handle(data: dict, cfg=None) -> str:
    """返回要打印的 JSON 字符串（None = 什么都不输出）。测试直接调它。"""
    tool = str(data.get("tool_name") or "")
    ti = data.get("tool_input") or {}
    if tool == "Bash":
        command, path = str(ti.get("command") or ""), None
    elif tool in ("Edit", "Write", "MultiEdit", "NotebookEdit"):
        command, path = None, str(ti.get("file_path") or "")
    else:
        return None
    if not command and not path:
        return None
    # 入口过一遍规范化（任务 2612132156）：命令或路径里带着编不了码的字符（孤立的代理项）时，
    # 规则命中之后算指纹那一步会抛 UnicodeEncodeError——一抛，各家钩子按「失败一律放行」把它放过去了。
    # 换成 U+FFFD 之后，下游（授权名单、规则判定、指纹、台账、事件、邮件、输出）拿到的都是编得了码的文本。
    # None 保持 None；不带坏字符的文本逐字不变。
    if command is not None:
        command = so.safe_text(command)
    if path is not None:
        path = so.safe_text(path)

    cfg = cfg if cfg is not None else so.load_config()
    agent, _source = _resolve_identity(data)
    global _EVENT_AGENT
    _EVENT_AGENT = agent        # 2611230863：发事件用触发方名字（取不到时 _send_event 退到 xdr）
    text = command or path
    dry = os.environ.get("NEXUS_SENSITIVE_DRYRUN") == "1"
    dry_file = os.environ.get("NEXUS_SENSITIVE_REQUESTS_FILE", "").strip()

    def _write(rec):
        """dryrun 时只写到指定文件（没指定就不写），保持「测试不落真账」。"""
        if not dry:
            so.append_request(rec, cfg=cfg)
        elif dry_file:
            so.append_request(rec, cfg=cfg, path=dry_file)

    # ① 授权名单：命中就只留痕
    entry = so.allow_hit(text, cfg=cfg)
    if entry:
        _write({"req_id": so.new_req_id(), "status": "auto", "rule": "allow-list", "agent": agent,
                "command": command, "path": path, "at": so.now_iso(),
                "note": f"授权名单 {entry.get('id')} 命中，放行"})
        return None

    # ② 规则匹配
    # 2611230863：用 classify_ex 拿「为什么放行」的说明（mem_search_loopback），写进 log 记录
    # 2612181216：把执行者与要写的内容交给判定——花钱命令按它当前任务的费用帽定，写入内容里带真实凭据值的字面量要拦
    _content = ti.get("content") if tool == "Write" else ti.get("new_string")
    rid, action, action_note = so.classify_ex(command=command, path=path, cfg=cfg, agent=agent,
                                              content=_content if isinstance(_content, str) else None)
    if not rid:
        # 2612300135：守卫没看出问题的写命令，放行 5 秒后核一遍有没有写到受保护路径——写到了却没出申请，就是绕过了守卫
        # （变量中转面）。观察器脱离着跑，这里不等它；起不来、跑岔了都不影响这一次放行。试跑不观察。
        if not dry:
            try:
                import guard_bypass_detector  # 同目录，随 hooks 三处同步；函数内导入：它缺了只少一道网，不碰判定
                guard_bypass_detector.watch_after_allow(agent, command, path, cfg)
            except Exception:  # silent: 观察器起不来不影响放行——钩子的本行是判定，不是观测  # noqa: BLE001 观察器起不来不影响放行——钩子的本行是判定，不是观测
                pass
        return None  # 普通操作：零输出零痕迹

    if action == "log":
        _write({"req_id": so.new_req_id(), "status": "auto", "rule": rid, "agent": agent,
                "command": command, "path": path, "at": so.now_iso(),
                "note": action_note})
        return None

    if action == "deny":
        req = so.new_req_id()
        _write({"req_id": req, "status": "denied", "rule": rid, "agent": agent,
                "command": command, "path": path, "at": so.now_iso()})
        # 2612181169：拒绝的原因取判定给出的说明（明文口令那条带正路指引）；
        # 没给说明的是删库那条，措辞照旧。
        why = action_note or "删库/无 WHERE 删除在任何库都不可接受（B2）。"
        return _deny(f"⛔ 敏感操作直接拒绝（规则 {rid}）：{why}\n"
                     f"申请编号 {req}（已记 denied，不会发邮件）。")

    # ②b 已批准的批次放行（任务 2612111840）：发起人是批次的声明者、批次已批准且没过期、
    # 这一条命中的是允许走批次的规则、守卫拿到的路径落在 Vault 根里面、匹配批次声明的某个通配、
    # 且不在永不走批次的范围里——全部成立才放行。取不到路径的命令（Bash）走不到这里。
    # 留痕用新的申请号，被引用的批次写在 note 里（沿用旧申请号会盖掉它的状态，MEM#120293）。
    # 2612111844：同指纹最近被用户拒绝过的，批次放不了行——用户明确的拒绝优先于批次放行。
    # 所以读申请台账、判「最近被拒过」提到了这里；③里「单条批准放行一次」与「最近被拒过就直接拒」
    # 两段本身没动，没有批次时守卫的行为与从前相同。
    _fp = so.command_fingerprint(agent, text)
    try:
        _recs = so.load_requests(cfg=cfg)
    except Exception as e:  # silent: 本模块没有日志器，只往标准错误说一声；读不了台账就当没有申请记录，下面照旧出申请  # noqa: BLE001
        print(f"[sensitive-ops] 读申请台账失败（{type(e).__name__}）：按没有申请记录处理，这一次照旧出申请", file=sys.stderr)
        _recs = {}
    _no_req = so.rejected_recent(_recs, _fp, agent)
    _batches = so.load_batches() if (path and rid in so.batch_rules(cfg)) else {}
    _batch = so.batch_for_path(_batches, agent, rid, path, cfg=cfg, statuses=("approved",))
    if _batch and not _no_req:
        _breq = so.new_req_id()
        _note_tail = (f"；由 {_batch['declared_by']} 代声明，任务 {_batch.get('task_ref')}"
                      + ("，主控自批" if _batch.get("self_approve") else "")      # 带自批标记的批次多这一段（任务 2612181208）
                      if _batch.get("declared_by") else "")
        _write({"req_id": _breq, "status": "auto", "rule": rid, "agent": agent,
                "command": command, "path": path, "at": so.now_iso(), "fp": _fp,
                "batch_id": _batch["batch_id"],
                "note": f"按批次 {_batch['batch_id']} 放行（批准人 {_batch.get('actor')}，"
                        f"{_batch.get('approved_at')} 批准{_note_tail}）"})
        if not dry:
            _send_event(f"敏感操作按批次放行 {_breq}（{rid}，批次 {_batch['batch_id']}）：{_mask(text, 80)}")
        return None

    # ③ 批准后重试放行一次（Task 2611230872）：同指纹 + 已批准 + 未用过 + 24h 内 → 放行并标已用
    # （申请台账在 ②b 已经读过，这里接着用。）
    _ok_req = so.reusable_approval(_recs, _fp, agent)
    if _ok_req:
        # 2612181216：同任务同文件合并过的申请（④a）批一次放行 merge_count 次，用满才标 consumed；
        # 没合并过的（merge_count 缺省 1）写下的留痕与状态与从前逐字相同。
        _ok_rec = _recs.get(_ok_req) or {}
        _mc = _ok_rec.get("merge_count")
        _uses = _mc if isinstance(_mc, int) and _mc > 1 else 1
        _uu = _ok_rec.get("uses_used")
        _used = (_uu + 1) if isinstance(_uu, int) and _uu > 0 else 1
        _last = _used >= _uses
        if not dry:
            try:
                if _last:
                    so.set_status(_ok_req, "consumed", note="批准后重试放行一次", actor=agent)
                    so.append_request({"req_id": _ok_req, "consumed_at": so.now_iso()}, cfg=cfg)
                else:
                    so.append_request({"req_id": _ok_req, "uses_used": _used}, cfg=cfg)
            except Exception as e:  # silent: 状态没改成也照旧放行这一次（与从前相同）；留痕那一条下面仍会写；本模块没有日志器，只往标准错误说一声  # noqa: BLE001
                print(f"[sensitive-ops] 申请 {_ok_req} 的状态没改成（{type(e).__name__}）：这一次照旧放行，台账里它可能还显示已批准",
                      file=sys.stderr)
        else:
            # 试跑不碰真实台账（任务 2612130227，未决池 #2674）：要留痕就写进试跑指定的文件，与真写同形
            if _last:
                _write({"req_id": _ok_req, "status": "consumed", "at": so.now_iso(), "actor": agent,
                        "note": "批准后重试放行一次"})
                _write({"req_id": _ok_req, "consumed_at": so.now_iso()})
            else:
                _write({"req_id": _ok_req, "uses_used": _used, "at": so.now_iso(), "actor": agent,
                        "note": "按合并申请放行（计一次）"})
        # 留痕必须用「新的 req_id」：账本按 req_id 归并，沿用旧编号会把那条申请的
        # consumed 状态覆盖成 auto（实测踩过）。被引用的申请编号写在 note 里。
        _write({"req_id": so.new_req_id(), "status": "auto", "rule": rid, "agent": agent,
                "command": command, "path": path, "at": so.now_iso(),
                "note": (f"按申请 {_ok_req} 放行（用户已批准，只放行这一次）" if _uses == 1 else
                         f"按申请 {_ok_req} 放行（用户已批准；同任务同文件合并申请，第 {_used}/{_uses} 次）")})
        return None
    if _no_req:
        # 2612111844：落在已批准批次范围内也一样拒，备注与提示里多一句说明。没有批次时两段文字与从前相同。
        _in_batch = f"在批次 {_batch['batch_id']} 范围内，但你最近被用户拒绝过，批次放不了行" if _batch else ""
        _write({"req_id": so.new_req_id(), "status": "rejected-repeat", "rule": rid, "agent": agent,
                "command": command, "path": path, "at": so.now_iso(),
                "note": f"同指纹被拒过: {_no_req}" + (f"；{_in_batch}" if _batch else "")})
        return _deny(f"⛔ 这条命令你最近被用户拒绝过（{_no_req}），不要换个写法重试。\n"
                     f"如确有需要，请向用户说明理由后再试，或换一个能被批准的做法。"
                     + (f"\n这一条{_in_batch}。用户想放行的话，可以单独批准刚才那条申请"
                        f"（sensitive-ops.sh approve {_no_req} --note …），再重试。" if _batch else ""))

    # ③b §2A 预授权贯通（任务 2612140185，未决池 #2883）：LOOP 开工边界批过的授权（LOOP.md §2A「预授权:」行）
    # 规则类与目标都对上、LOOP 在跑、窗口未过、不在宵禁（宵禁里要有用户明示：登记的豁免，或带裁定的启动前澄清记录）
    # → 放行并留痕。放在「最近被拒」之后——用户的明确决定永远优先于预授权。解析失败、任何一处不匹配、读不了 LOOP 文件，
    # 都当不贯通，照旧走下面的 ask。留痕用新的申请号，被引用的 LOOP 与行号写在 preauth 与 note 里（沿用旧编号会盖掉那条申请的状态）。
    _match = getattr(so, "preauth_matches", None)
    _why = []       # 2612160853：没盖住的原因（哪一行、为什么），写进拦截提示——从前只说「被拦下了」，主控无从改预授权行
    _hits = _match(rid, path=path, command=command, agent=agent, cfg=cfg, explain=_why) if _match else []
    if _hits:
        _h = _hits[0]
        _preq = so.new_req_id()
        _basis = _h.get("curfew_basis") or ""     # 宵禁里放行的依据（任务 2612292000）：exempt=登记的豁免，clarified=§2A 启动前澄清记录；白天为空
        _basis_note = {"exempt": "；宵禁里放行：登记的宵禁豁免",
                       "clarified": "；宵禁里放行：§2A 启动前澄清记录（用户明示）"}.get(_basis, "")
        _pre = {"loop_id": _h["loop_id"], "line": _h["line_no"], "file": _h["file"]}
        if _basis:
            _pre["curfew_basis"] = _basis
        _write({"req_id": _preq, "status": "auto", "rule": rid, "agent": agent,
                "command": command, "path": path, "at": so.now_iso(), "fp": _fp,
                "preauth": _pre,
                "note": f"§2A 预授权贯通（LOOP {_h['loop_id']} 行 {_h['line_no']}）{_basis_note}"})
        if not dry:
            _send_event(f"敏感操作按 §2A 预授权放行 {_preq}（{rid}，LOOP {_h['loop_id']} 行 {_h['line_no']}）：{_mask(text, 80)}")
        return None

    # ④ ask：生成编号 → 写登记行 → 立刻返回拦截；外发交给脱离的子进程（任务 2612130227，未决池 #2679）
    # 2612111840：发起人有一个有效、范围盖住这条路径的批次（声明中或已批准），而这一条因为别的
    # 原因没被放行（比如批次还没批）——申请记录里写上批次号，邮件里讲清楚。
    _stamp = so.batch_for_path(_batches, agent, rid, path, cfg=cfg) if _batches else None
    # 2612181216：判定给了说明的（内容里带真实凭据值那一条）把说明带给执行者——正路写在里面；别的申请说明是空的，提示照旧
    _tail = (f"\n为什么拦：{action_note}" if action_note else "")
    # 2612251444 第二层防呆：凭据值命中时把「改用什么」写进提示——按被拦命令形状给封装命令（文档知道防不住手滑，MEM#151791）；
    # getattr 是给注入替身 so 模块的用例留的（它们没有这个函数）
    _hint = getattr(so, "credential_rewrite_hint", None)
    _tail += (_hint(command) if (_hint and rid == "money_or_creds") else "")
    _tail += (f"\n这一条属于批次 {_stamp['batch_id']}：可以整批批准（批准后同批次范围内的后续操作不再逐条问）。"
              if _stamp else "")
    # 2612160853：在跑的 LOOP 带了预授权行却没盖住这一条 → 提示里写明是哪一行、为什么（从前只说被拦下，主控无从改预授权行）
    # 窗口已过的旧行排在前面会把真正的原因挤出提示（2026-12-30 实证：两行旧 LOOP 占满前两条）；先列还有效的行，过期的只报行数
    _live = [w for w in _why if "窗口已过" not in w]
    _expired = len(_why) - len(_live)
    _tail += (f"\n在跑的 LOOP 有预授权行却没盖住这一条：" + "；".join(_live[:2] or _why[:1])
              + (f"（另有 {_expired} 行窗口已过，略）" if _expired else "")
              + "\n可改 §2A 预授权行（部署 / 上传写 主机=<ip>，整条命令按形状写 命令=<通配>）；派单前先预演："
              "`sensitive-ops.sh preauth test --command \"…\"`，逐行核对：`sensitive-ops.sh preauth lint`" if _why else "")
    # ④a 同任务同文件申请合并（任务 2612181216，守卫规则⑭，用户 2026-12-20 09:5x 裁定）：编辑工具的又一条改动，
    # 同一个人、同一条规则、同一个文件在这张单开跑之后已经有一条挂着没批的申请 → 不另开申请，在那条上记一笔（merge_count 加一）。
    # 批一次就放行几处（③里按次数计）。三个限定：只合并编辑工具的（指纹是「人 + 文件路径」，文件级批准盖得住），
    # Bash 命令的指纹是命令全文，同一命令被拦两次合并了就会批一次跑两次；只在执行者有在跑的任务、读得到开跑时刻时合并
    # （「同任务」= 申请不早于开跑时刻；没有任务的会话照旧每次一条申请，登记行的字段也不增）；台账在这里重读一遍——
    # ②b 读的那份可能已经旧了（申请在这中间被批了的话，③已经放行，走不到这里）。只发一条总线事件，不再发邮件、不再过门禁。
    _merge, _n = None, 1
    _task_started = so.current_task_started(agent) if (path and not command) else None
    if _task_started is not None:
        try:
            _merge = so.mergeable_pending(so.load_requests(cfg=cfg), _fp, agent, rid, not_before=_task_started)
        except Exception:  # silent: 台账这一刻读不了就当没有可并入的申请，照新申请走  # noqa: BLE001
            _merge = None
        if _merge:
            _merge, _n = _merge[0], _merge[1] + 1
            _write({"req_id": _merge, "merge_count": _n, "merged_at": so.now_iso(), "agent": agent, "rule": rid})
            _mtail = (f"\n这是同一个文件的第 {_n} 处改动，已并入既有申请 {_merge}（同任务同文件合并，不另开申请）："
                      f"批准 {_merge} 一次就放行这 {_n} 处。")
            if dry:
                return _deny(f"🔴 敏感操作已拦下（规则 {rid}），已并入既有申请 {_merge}"
                             f"（试跑：只记了试跑台账，不外发）。" + _mtail + _tail)
            if _spawn_merged(_merge, _n) != "spawned":
                return _deny(f"🔴 敏感操作已拦下（规则 {rid}），已并入既有申请 {_merge}；总线事件没起来，"
                             f"请把申请编号直接告诉用户。" + _mtail + _tail)
            return _deny(f"🔴 敏感操作已拦下（规则 {rid}），已并入既有申请 {_merge}，总线事件已交后台发出；不另发邮件。"
                         + _mtail + _tail)
    req = so.new_req_id()
    _pending = {"req_id": req, "status": "pending", "rule": rid, "agent": agent,
                "command": command, "path": path, "at": so.now_iso(), "fp": _fp}
    if _stamp:
        _pending["batch_id"] = _stamp["batch_id"]
    _write(_pending)
    if dry:
        if dry_file:
            return _deny(f"🔴 敏感操作已拦下（规则 {rid}），已记申请编号 {req}（试跑：只记了试跑台账，不外发）。\n"
                         f"可先做别的事，用 `sensitive-ops.sh status {req}` 查询；批准后重试。" + _tail)
        return _deny(f"🔴 敏感操作已拦下（规则 {rid}）。试跑：没有记台账，也没有外发。" + _tail)
    # 从前是「发邮件 → 发事件 → 过门禁 → 写外发行 → 才返回拦截」，外发一卡住整个钩子进程被掐掉，拦截意见送不到。
    # 现在登记行一落盘就返回；三件外发与外发行由脱离的子进程去做，它读的就是刚写下的这一行。
    if _spawn_outbound(req) != "spawned":
        _head = (f"🔴 敏感操作已拦下（规则 {rid}），已记申请编号 {req}；外发没起来，邮件与事件都没有发，"
                 f"请把申请编号直接告诉用户。")
    else:
        # 2612181211：邮件是兜底通道。发不发由子进程按总线在场定（钩子进程里不查总线、不等那一下），这里只按口径说清楚
        _mode = _mail_mode(cfg)
        if _mode in ("on", "env 1"):
            _head = f"🔴 敏感操作已拦下（规则 {rid}），已记申请编号 {req}，提问邮件与总线事件已交后台发出，等用户决定。"
        elif _mode == "fallback":
            _head = (f"🔴 敏感操作已拦下（规则 {rid}），已记申请编号 {req}、总线事件已交后台发出；"
                     f"提问邮件是兜底通道：总线里没有在线主控时才发。")
        else:
            _head = (f"🔴 敏感操作已拦下（规则 {rid}），已记申请编号 {req}、总线事件已交后台发出；"
                     f"提问邮件按配置不发。")
    return _deny(_head + "\n"
                 f"可先做别的事，用 `sensitive-ops.sh status {req}` 查询；批准后重试。" + _tail)


def main() -> int:
    if len(sys.argv) == 3 and sys.argv[1] == "__outbound":
        return run_outbound(sys.argv[2])   # 外发子进程的入口：与钩子入口分开，不读标准输入
    if len(sys.argv) == 4 and sys.argv[1] == "__merged":
        return run_merged(sys.argv[2], int(sys.argv[3]))   # 申请合并后只发总线事件的子进程入口（任务 2612181216）
    if sys.stdin is None or sys.stdin.isatty():
        return 0
    try:
        data = json.load(sys.stdin)
        if not isinstance(data, dict):
            return 0
    except Exception:  # silent: 标准输入不是合法 JSON（空输入、被截断的输入）——按设计放行防误伤；钩子入口没有别处可报，这里不往外写  # noqa: BLE001
        return 0  # 解析失败一律放行（防误伤）
    out = handle(data)
    if out:
        print(out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
