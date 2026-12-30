#!/usr/bin/env python3
"""waitcallback_bg_guard.py — PreToolUse hook (Bash matcher).

09101936 会话根修（用户定向「犯错误要做修复，以后不犯」）：wait_callback.sh
监控只能用 harness run_in_background 挂——用 shell `&`/nohup/disown/setsid
在前台 Bash 调用内后台化，工具调用结束进程即被杀，done 通知永远丢失
（0910 kimi 1253 实证：用户看着完工主控不知情；重蹈 Task597/§8.2 已知禁令）。

既有 dispatch_waitcallback_guard.py 在 PostToolUse（事后提醒，§11 记录 4 次
被忽略）——本 hook 在 PreToolUse 硬拦（deny），把禁令从自觉变成强制。

设计：
- 只盯「真正执行等待器」的命令：脚本路径出现在命令位，或作为 bash/sh/zsh/
  source/python3 的参数；只读命令（ls/cat/grep）或引号文本里提到脚本名一律
  放行。带 --show-max-wait 的调用（只打印上限就退出）放行。
- tool_input.run_in_background=true（harness 后台载体）且命令里没有
  nohup/disown/setsid/落单 `&` → 放行；=false 且真正执行等待器 → 拒绝。
  字段缺失时保持保守（不新增「前台拒执」）：只拦 shell 后台化，干净调用放行，
  与旧版一致——这样 harness 后台调用在字段缺失时不会被误拦。
- `&&` 是连接符不是后台化；`2>&1`/`>&1` 这类重定向里的 & 先剥除再扫描。
- 解析失败/不命中 → 放行（fail-open，同 dup_window_guard 惯例）。

2612041629 修正（主控三次误拦亲历）：旧版把 `cd … && bash 等待器` 里的 `&&`
当成后台化、把只在命令文本里出现脚本名的只读命令也拦下。三次都不是真的在
后台化。
"""
import json
import re
import sys

_REDIRECT_RE = re.compile(r"\d*>\s*&\d*")
_DANGEROUS_WORDS_RE = re.compile(r"\b(?:nohup|disown|setsid)\b")
_LONE_AMP_RE = re.compile(r"(?<![&])&(?![&])")
_SEGMENT_SPLIT_RE = re.compile(r"&&|\|\||[;|\n]")
_EXEC_SHELLS = {"bash", "sh", "zsh", "source", "python3", "python", "."}
_PREFIX_CMDS = {"nohup", "setsid", "env", "time", "sudo"}
WAITER_NAME = "wait_callback.sh"


def _strip_quotes(token: str) -> str:
    return token.strip("\"'")


def _executes_waiter(command: str) -> bool:
    """命令会不会真正执行等待器：脚本路径出现在命令位，或作为 bash/sh/zsh/
    source/python3 的参数。只读命令参数或引号文本里提到脚本名不算——
    主控 2612041629 亲历：一条只读 ls 只因文本里有脚本名就被拦。"""
    for seg in _SEGMENT_SPLIT_RE.split(command):
        toks = [_strip_quotes(t) for t in seg.split() if t]
        # 剥掉行首的环境变量赋值与包装命令（nohup/setsid/env/…），露出真正执行的首词
        while toks and (("=" in toks[0] and not toks[0].startswith("-"))
                        or toks[0] in _PREFIX_CMDS):
            toks = toks[1:]
        if not toks:
            continue
        head = toks[0]
        if head.endswith(WAITER_NAME):
            return True
        if head in _EXEC_SHELLS and any(a.endswith(WAITER_NAME) for a in toks[1:]):
            return True
    return False


def _has_dangerous_bg(cmd: str) -> bool:
    """命令在用 shell 手段后台化：nohup/disown/setsid，或落单的 `&`。
    先剥除 `2>&1` 这类重定向里的 &，再把 `&&` 当连接符排除——旧版把主控
    后台等待命令里的 `cd … && bash 等待器` 误判成后台化（2612041629）。"""
    cleaned = _REDIRECT_RE.sub("", cmd)
    if _DANGEROUS_WORDS_RE.search(cleaned):
        return True
    return bool(_LONE_AMP_RE.search(cleaned))


def main():
    try:
        payload = json.load(sys.stdin)
    except Exception:
        sys.exit(0)  # 解析失败不拦截（fail-open）

    tool_input = payload.get("tool_input", {})
    command = tool_input.get("command", "")
    if WAITER_NAME not in command:
        sys.exit(0)  # 与监控无关，放行
    if "--show-max-wait" in command:
        sys.exit(0)  # 只打印上限就退出，不挂等待，放行
    if not _executes_waiter(command):
        sys.exit(0)  # 只读/引用脚本名，不真正执行，放行

    run_in_background = tool_input.get("run_in_background")

    if _has_dangerous_bg(command):
        deny()
    if run_in_background is True:
        sys.exit(0)  # harness 后台载体且无 shell 后台化，放行
    if run_in_background is False:
        deny()  # 前台真正执行等待器：阻塞工具调用且易被杀，拒绝
    sys.exit(0)  # 字段缺失保持保守：干净调用放行（与旧版一致）


def deny():
    msg = (
        "wait_callback.sh 禁止用 shell &/nohup/disown/setsid 后台化或在前台执行——"
        "前台 Bash 调用结束进程即被杀，done 通知永远丢失"
        "（0910 kimi 1253 实证；重蹈 Task597/§8.2）。\n"
        "正确做法：Bash 工具调用加 run_in_background=true 裸跑"
        "`bash ~/.hermes/scripts/wait_callback.sh <task_id> <dir>`，"
        "挂完 30s 内 pgrep -fl wait_callback 确认进程活，通知走 task notification 通道。"
    )
    output = {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "additionalContext": msg,
        },
    }
    print(json.dumps(output, ensure_ascii=False))
    sys.exit(0)


if __name__ == "__main__":
    main()
