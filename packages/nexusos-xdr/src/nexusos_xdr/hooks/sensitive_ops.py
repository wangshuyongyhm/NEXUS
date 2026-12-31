#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""sensitive_ops.py — 敏感操作分类器 + 申请/授权命令行（Task 2611230846）。

单一判断入口：守卫（sensitive_ops_guard.py）与命令行（nexusos_xdr/sensitive-ops.sh）都调这里，
不许各写一套匹配逻辑。规则全部来自 nexusos_xdr/etc/sensitive-ops.yaml（用户可改）。

判定顺序（守卫侧）：授权名单 → 逐条规则 → 都不命中就什么都不做。
写文件命中路径规则时命令规则不适用。路径规则比对两处（任务 2612181211）：编辑工具传来的文件路径，以及 Bash 命令里
处在写入位置上的路径（重定向目标、cp / mv 的目标、tee 与 sed -i 的文件、python 的写调用，见 command_write_targets）；
命令里别的位置上出现的路径不套路径规则——读文件、grep、执行薄壳、派单路径都不是在写它。
批次（任务 2612111840）：规则配置里有 batch 段才开；开了之后守卫在「直接拒绝」之后、
「批准后重试」之前多一段——已批准的批次范围内放行并留审计记录；同指纹最近被用户拒绝过的不放，
通配要规范路径与真实路径都命中（任务 2612111844）。规则配置每次调用现读
（钩子每次工具调用都是一个新进程），改配置不用重启任何东西。
"""
from __future__ import annotations   # 3.9 兼容：PEP604 联合类型注解不在定义时求值（任务 2612181225，零逻辑变化）

import ast
import fnmatch
import hashlib
import json
import logging
import os
import re
import secrets
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

SEVERITY = {"deny": 3, "ask": 2, "log": 1}
CONFIG_REL = "05-System/自动化脚本/nexusos_xdr/etc/sensitive-ops.yaml"
# 本模块从前没有日志器，只在「必须让人看见的降级」上写日志（规则配置读失败、身份解析出错，任务 2612181208）。
# 日志缺省只到标准错误；钩子路径的标准输出是给宿主解析的判定，永远不碰。
logger = logging.getLogger("sensitive-ops")


def safe_text(text) -> str:
    """把文本变成一定编得了码的：U+D800–U+DFFF 这个代理区里的码点逐个换成 U+FFFD，其余字符原样，长度不变。

    为什么要这一步（任务 2612132156）：Python 按 UTF-8 解环境变量、标准输入与命令行参数时，遇到不合法的字节会解成
    U+DC80–U+DFFF（surrogateescape）；客户端把超长入参从中间截断就是这种形态。这类文本拿去 encode("utf-8") 会抛
    UnicodeEncodeError——守卫在规则命中之后算指纹那一步就抛在这里，而各家钩子的口径是「守卫出错不挡工具」，
    恰好是该拦的那一类被放过去了。换成 U+FFFD（一个换一个）既能一眼认出是坏字符，又不改变文本长度。
    编得了码的文本原样返回（同一个对象），所以不带坏字符的输入逐字不变。
    """
    s = str(text if text is not None else "")
    if not any(0xD800 <= ord(ch) <= 0xDFFF for ch in s):
        return s
    return "".join("\ufffd" if 0xD800 <= ord(ch) <= 0xDFFF else ch for ch in s)


def vault_root() -> Path:
    """找 Vault 根：环境变量 > 包内单源锚点 > 从本文件向上找 > ~/.nexus/vault-root 哨兵。找不到返回空路径。"""
    env = os.environ.get("NEXUS_VAULT_ROOT", "").strip()
    if env and Path(env).is_dir():
        return Path(env)
    try:
        from nexusos_xdr._vault_env import VAULT_ROOT as _VR
        p = Path(str(_VR))
        if "nonexistent" not in str(p) and p.is_dir():
            return p
    except Exception:  # silent: 包内锚点模块导不进来（包不在导入路径上）就换下一种找法——逐级向上找、读哨兵文件  # noqa: BLE001 包内锚点模块导不进来（包不在导入路径上）就换下一种找法——逐级向上找、读哨兵文件
        pass
    for base in Path(__file__).resolve().parents:
        if (base / "05-System/NEXUS-CONSTRAINT").is_dir():
            return base
    sentinel = Path.home() / ".nexus" / "vault-root"
    try:
        p = Path(sentinel.read_text(encoding="utf-8").strip())
        if p.is_dir():
            return p
    except OSError:
        pass
    return Path("")


def config_path() -> Path:
    env = os.environ.get("NEXUS_SENSITIVE_OPS_CONFIG", "").strip()
    if env:
        return Path(env).expanduser()
    return vault_root() / CONFIG_REL


def _expand(s) -> str:
    """只对路径类字段展开 <R> 与 ~（命令正则不能展开）。"""
    return str(s).replace("<R>", str(vault_root())).replace("~", str(Path.home()), 1) if isinstance(s, str) else str(s)


def load_config(path=None) -> dict:
    p = Path(path).expanduser() if path else config_path()
    try:
        import yaml
        cfg = yaml.safe_load(p.read_text(encoding="utf-8")) or {}
    except Exception:
        # 规则读失败的那一下守卫手里是空规则（空规则＝什么都不拦）：这一声必须让人听见，不能静默
        logger.exception("规则配置读不到或写坏了，按空规则处理——守卫此刻不拦任何东西；配置文件 %s", p)
        return {"rules": [], "allow_file": "~/.nexus/xdr/sensitive-ops-allow.json",
                "requests_file": "~/.nexus/xdr/sensitive-requests.jsonl", "_error": str(p)}
    for rule in cfg.get("rules") or []:
        if isinstance(rule.get("paths"), list):
            rule["paths"] = [_expand(x) for x in rule["paths"]]
    for key in ("allow_file", "requests_file"):
        if cfg.get(key):
            cfg[key] = _expand(cfg[key])
    return cfg


def _hit(patterns, text, expand=False) -> bool:
    if not text or not patterns:
        return False
    t = str(text)
    for pat in patterns:
        p = _expand(pat) if expand else str(pat)
        if p and re.search(p, t):
            return True
    return False


def _path_forms(path) -> list:
    """入参路径的几种写法：原样；家目录缩写展开后的；相对写法按当前目录、按 Vault 根各拼出的绝对路径（规范化）。
    绝对路径只有原样一种——结果与展开这个概念出现之前完全相同。任何情况不抛（含当前目录已被删掉、os.getcwd 取不到）。"""
    forms = [path]
    try:
        exp = os.path.expanduser(path)
    except Exception:  # silent: 家目录展开不了就按原样比，下面再按当前目录、Vault 根各拼一种写法——宁可多比，不漏  # noqa: BLE001 家目录展开不了就按原样比，下面再按当前目录、Vault 根各拼一种写法——宁可多比，不漏
        exp = path
    if exp != path:
        forms.append(exp)
    if not os.path.isabs(exp):
        bases = []
        try:
            bases.append(os.getcwd())
        except Exception:  # silent: 当前目录取不到（已被删掉等）就不拼按当前目录的那一种写法，其余写法照比  # noqa: BLE001 当前目录取不到（已被删掉等）就不拼按当前目录的那一种写法，其余写法照比
            pass
        root = vault_root()
        if str(root) not in ("", "."):
            bases.append(str(root))
        for base in bases:
            forms.append(os.path.normpath(os.path.join(base, exp)))
    return forms


def _path_hit(patterns, path: str) -> bool:
    """路径规则用 glob 语义；'*' 一律跨目录（fnmatch 行为），够用且不会漏。
    入参先展开成几种写法再比：客户端给相对路径或家目录缩写时，原样比不上按绝对路径写的模式（任务 2612131749）。"""
    if not path:
        return False
    return any(p and fnmatch.fnmatchcase(form, p) for p in (patterns or []) for form in _path_forms(path))


def _push_action(command: str, rule: dict) -> str:
    trusted = [str(x) for x in (rule.get("trusted_remotes") or [])]
    toks = [t for t in command.split() if not t.startswith("-")]
    remote = toks[toks.index("push") + 1] if "push" in toks and toks.index("push") + 1 < len(toks) else ""
    return "log" if remote and remote in trusted else "ask"


def _prod_action(command: str, rule: dict) -> str:
    hosts = [str(x) for x in (rule.get("prod_hosts") or [])]
    m = re.search(r"[\w.+-]+@([\w.-]+)", command)
    if not hosts:
        return "ask"
    if m and m.group(1) in hosts:
        return "ask"
    return "log" if m else "ask"


# ---------------- 命令的结构视图（任务 2612160853，未决池 #2883）----------------
# 判断标准：一条命令算不算某个操作，看它实际执行了什么，不看文本里出现了什么字。从前 LOOP 里写任务书、记事、
# 建目录、派单，命令文本里带着 ssh 示例、部署脚本名、远端主机名，一律被当成「在连远端 / 在部署」。
# 文本分三种，分开对待：
#   · 写进文件的数据——heredoc 的正文，读它的管线只有 cat / tee 这类只搬运的命令（或 git commit 读提交说明），
#     而且写出的文件在这一条命令里没有再被用到。它不是在执行：所有规则都不看它。
#     写出的文件在同一条命令里又被当代码用（cat > x.sh <<EOF … EOF; bash x.sh，或拷贝改名、喂给 shell、读进 $(…)）
#     → 正文按 shell 代码算，和从前一样；只是列一下、看几行、算校验和，或是出现在给总线的 JSON 里 → 不算。
#   · 引号里的参数——只有 prod_ops 不看：那是交给别的脚本、别的命令的文字（bash steer.sh ac "…ssh root@… 部署…"、
#     git commit -m "…prod-deploy…"、mkdir "task/<号>-prod-deploy-…"）。所在的命令会把引号里的内容当代码执行的
#     （bash -c "…"、eval "…"、python -c "…"、$(…) 与反引号）→ 照算。别的规则照旧看引号里的内容：对它们来说
#     引号里往往就是操作本身（ssh 主机 "rm -rf /srv/old"、psql -c "DELETE …"）。
#   · 喂给 shell 的 heredoc 正文（bash <<EOF）——本身又是一段 shell 命令，按同一套办法再看一层（最多三层）：
#     里面再嵌的 python heredoc 就是解释器代码，引号参数是干什么的也按同一套口径认。表头是 ssh 的，正文是远端代码，
#     按原文认。
#   · 解释器代码——python / node / ruby / perl 的 heredoc 正文与 -c / -e 参数：只有调起子进程 / 执行命令的那一句算
#     （subprocess.run(…)、os.system(…)、exec(…)）；写在变量、文档、注释里的 ssh、部署脚本名是文字，不是在执行。
# 任何一步出错 → 退回「整条命令按原文匹配」，和从前完全一样（结构解析不明白，就当什么都可能执行）。
_MASK = "·"
_HEREDOC_OP_RE = re.compile(r"(?<![<\w$])<<(?P<dash>-?)\s*(?P<q>['\"]?)(?P<tag>[A-Za-z_]\w*)(?P=q)")
_OPERATOR_CHARS = ";&|()`<>\n"
_REDIRECT_OPS = frozenset({">", ">>", "<", "<<", "<<<", ">&", "<&", ">|"})
_OPERATORS = frozenset({";", "&", "&&", "|", "||", "(", ")", "`", "\n"})
_SHELL_WORDS = frozenset({"bash", "sh", "zsh", "dash", "ksh", "ash"})
_INTERP_WORD_RE = re.compile(r"python[0-9.]*|node|nodejs|ruby|perl|php[0-9.]*|lua")
_REMOTE_TOOLS = frozenset({"ssh", "scp", "rsync", "sftp"})
_DATA_SINKS = frozenset({"cat", "tee"})
_CODE_READER_RE = re.compile(r"(?<![\w.-])(?:xargs|parallel|eval|source|expect)(?![\w.-])")
_ASSIGN_RE = re.compile(r"[A-Za-z_]\w*=[^\s]*")
_KEYWORD_WORDS = frozenset({"then", "do", "else", "elif", "!"})
_WRAPPER_WORDS = frozenset({"sudo", "nohup", "time", "exec", "command", "env", "nice", "ionice", "setsid", "stdbuf",
                             "flock", "sshpass", "timeout", "watch", "doas", "arch", "xcrun", "builtin"})
_WRAPPER_POSITIONAL = {"flock": None, "xcrun": None, "timeout": r"^[\d.]+[smhd]?$"}   # 前缀后面不带的、像位置参数的（flock 文件、xcrun 工具名、timeout 时长）；None = 恰好一个
_WRAPPER_VALUE_OPTS = {          # 前缀命令里后面还跟一个值的选项（sudo -u 用户、nice -n 10、timeout -k 5 …）
    "sudo": frozenset({"-u", "-g", "-U", "-r", "-C", "-t", "-T", "-p", "-c", "-h", "-D", "-R"}),
    "nice": frozenset({"-n"}), "ionice": frozenset({"-c"}), "sshpass": frozenset({"-p", "-f", "-P"}),
    "timeout": frozenset({"-s", "-k", "--signal", "--kill-after"}), "flock": frozenset({"-w", "-E", "-x", "-o"}),
    "xcrun": frozenset({"--sdk", "--toolchain", "--destination", "--arch"}), "watch": frozenset({"-n", "-i", "-e", "-t"}),
    "arch": frozenset({"-arch"}), "env": frozenset({"-u", "-C", "-S"}), "stdbuf": frozenset({"-i", "-o", "-e"}),
    "doas": frozenset({"-u", "-C"}),
}
_RUNNER_WORDS = frozenset({"npm", "yarn", "pnpm", "bun", "make", "just", "task", "ninja"})
_RUNNER_SUBWORDS = frozenset({"run", "run-script", "exec", "execute"})
# 写出的文件「又被提到」时，哪些用法不算当代码用（任务 2612160853）：只看不动内容的命令；git 的只读与暂存子命令；
# 文件名出现在一串文字里（给总线的 JSON、说明）时的那几个命令。不在这几张表里的一律算——拿不准就按执行算。
_SAFE_READERS = frozenset({"cat", "head", "tail", "less", "more", "wc", "ls", "stat", "file", "du", "md5", "md5sum", "shasum",
                           "sha1sum", "sha256sum", "grep", "egrep", "fgrep", "rg", "awk", "sed", "sort", "uniq", "cut", "tr",
                           "column", "diff", "cmp", "jq", "yq", "nl", "strings", "basename", "dirname", "realpath", "readlink",
                           "test", "[", "[[", "echo", "printf", "true", "false", ":", "chmod", "chown", "touch"})
_SAFE_MENTION = frozenset({"curl", "wget", "echo", "printf", "jq", "true", "false", ":", "git"})
_SAFE_GIT = frozenset({"add", "status", "diff", "log", "show", "blame", "cat-file", "ls-files", "ls-tree", "check-ignore",
                       "rev-parse", "commit", "describe", "shortlog", "grep", "merge-base", "branch", "tag"})
_BOUNDARY_TOKENS = (";", "&", "&&", "|", "||", "(", ")", "`")
_REMOTE_WORD_RE = re.compile(r"(?<![\w./-])(?:ssh|scp|rsync|sftp)(?![\w.-])")
_USER_HOST_RE = re.compile(r"[\w.+-]+@([\w.-]+)")
_DEVICES = frozenset({"", "/dev/null", "/dev/stdout", "/dev/stderr", "/dev/tty", "/dev/fd/1", "/dev/fd/2", "/dev/zero"})
_SCRIPT_EXTS = ("sh", "bash", "zsh", "py", "js", "mjs", "cjs", "ts", "rb", "pl", "php", "lua", "yml", "yaml",
                "json", "toml", "ini", "cfg", "conf")
_CODE_CALL_RE = re.compile(
    r"subprocess\.\w+|os\.system|os\.popen|os\.exec\w*|os\.spawn\w*|os\.posix_spawn\w*|child_process\.\w+"
    r"|\bexecSync\b|\bexecFileSync\b|\bspawnSync\b|\bsystem\(|%x\b|IO\.popen|Open3\.|Runtime\.getRuntime|ProcessBuilder"
    r"|\bexec\w*\(")
_INTERP_CODE_OPTS = frozenset({"-c", "-e", "-E", "-m", "-p", "-r", "-R", "--command", "--eval", "--execute",
                               "--module", "--print", "--require", "--run", "--rc"})
_INTERP_LIST_RE = re.compile(      # 解释器代码里用列表调远端命令：'ssh', …, '用户@主机'（文本正则认不出这种写法）
    r"""['"](ssh|scp|rsync|sftp)['"]\s*,\s*(?:['"][^'"\n]*['"]\s*,\s*){0,8}['"][\w.+-]+@[\w.-]+""")
_ROLE_RE = re.compile(r"(?:^|[\s;&|(`])(?:[\w.-]*/)?((?:ba|z|da|k|a)?sh|python[0-9.]*|node|nodejs|ruby|perl|php[0-9.]*"
                      r"|lua|eval)((?:\s+-{1,2}[\w.-]+)*)\s*$")
_PIPE_SHELL_RE = re.compile(       # 管道 / && 之后紧跟一个读标准输入的 shell 或解释器：前面的引号参数就是喂给它的代码
    r"(?<![\w.-])[|&]{1,2}\s*(?:sudo\s+|nohup\s+|time\s+|exec\s+|env\s+(?:\S+\s+)*)?(?:[\w.-]*/)?"
    r"(?:(?:ba|z|da|k|a)?sh(?:\s+-{1,2}[\w-]+)*|(?:python[0-9.]*|node|nodejs|ruby|perl|php[0-9.]*|lua)\s+(?:-{1,2}[\w-]+\s+)*-)"
    r"\s*(?:$|[;&|)])")


def _shell_tokens(text: str, spans: bool = False) -> list:
    """按 shell 的读法粗切成词：引号里的空白不切、引号本身剥掉；运算符、重定向符、换行各算一个词。
    spans=True 时每项是 (词, 起点, 终点)，起终点是这个词在原文里的位置（含引号）。不求全，够用。"""
    toks, buf, quote, i, n, begin = [], [], None, 0, len(text), 0

    def flush(end):
        if buf:
            toks.append(("".join(buf), begin, end) if spans else "".join(buf))
            buf.clear()
    while i < n:
        c = text[i]
        if c == "\\" and i + 1 < n and quote != "'":
            if not buf:
                begin = i
            buf.append(text[i + 1])
            i += 2
            continue
        if quote:
            if c == quote:
                quote = None
            else:
                buf.append(c)
        elif c in "'\"":
            if not buf:
                begin = i
            quote = c
        elif c in " \t\r":
            flush(i)
        elif c in _OPERATOR_CHARS:
            flush(i)
            if text.startswith("<<<", i):
                toks.append(("<<<", i, i + 3) if spans else "<<<")
                i += 3
                continue
            two = text[i:i + 2]
            if two in (">>", "<<", "&&", "||", ">&", "<&", ">|"):
                toks.append((two, i, i + 2) if spans else two)
                i += 2
                continue
            toks.append((c, i, i + 1) if spans else c)
        else:
            if not buf:
                begin = i
            buf.append(c)
        i += 1
    flush(n)
    return toks


def _exec_name_tokens(masked: str) -> list:
    """遮罩视图里「处在被执行位置」的词：命令词；bash / sh / python / node 这类后面的脚本路径（含 -m 的模块名）；
    npm run / make 这类后面的任务名。命令词前面的 sudo / nohup / timeout / VAR=x 这类前缀跳过。
    一段命令的第一个词就是它实际执行的命令——_quoted_arg_role 也靠这个认 ssh / scp / rsync。"""
    toks = _shell_tokens(masked)
    out, i, n = [], 0, len(toks)
    expect, redirect = True, False
    while i < n:
        tok = toks[i]
        if tok in _OPERATORS:
            expect, redirect = True, False
        elif tok in _REDIRECT_OPS:
            redirect = True
        elif redirect:
            redirect = False                      # 重定向的目标不是命令
        elif not expect:
            pass
        elif _ASSIGN_RE.fullmatch(tok) or tok in _KEYWORD_WORDS:
            pass                                  # VAR=x、then、do：后面才是命令
        elif tok.rsplit("/", 1)[-1] in _WRAPPER_WORDS:
            base = tok.rsplit("/", 1)[-1]
            i += 1
            valued = 0
            while i < n and toks[i] != "-" and toks[i].startswith("-"):
                valued += toks[i] in _WRAPPER_VALUE_OPTS.get(base, ())
                i += 1
            positional = _WRAPPER_POSITIONAL.get(base, "")
            if not valued and positional != "":    # 没带选项值时才可能是位置参数（sshpass -e 后面的 scp 不是它的参数）
                while i < n and toks[i] not in _OPERATORS and toks[i] not in _REDIRECT_OPS \
                        and (positional is None or re.match(positional, toks[i])):
                    i += 1
                    if positional is None:
                        break
            for _ in range(valued):                 # 选项后面跟的值（sudo -u 的用户名、nice -n 的 10）
                if i < n and toks[i] not in _OPERATORS and toks[i] not in _REDIRECT_OPS:
                    i += 1
            continue
        else:
            out.append(tok)
            base = tok.rsplit("/", 1)[-1]
            i += 1
            if base in _SHELL_WORDS or _INTERP_WORD_RE.fullmatch(base):
                while i < n and toks[i] != "-" and toks[i].startswith("-"):
                    i += 1
            elif base in _RUNNER_WORDS:
                while i < n and toks[i] != "-" and toks[i].startswith("-"):
                    i += 1
                while i < n and toks[i] in _RUNNER_SUBWORDS:
                    i += 1
                while i < n and toks[i] != "-" and toks[i].startswith("-"):
                    i += 1
            elif base in ("source", "."):
                pass                              # source / . 后面就是脚本：下一步取到它
            else:
                base = ""
            if base and i < n and toks[i] not in _OPERATORS and toks[i] not in _REDIRECT_OPS:
                out.append(toks[i])               # 脚本路径、模块名或任务名
            expect = False
            continue
        i += 1
    return out


def _pipeline_words(text: str) -> list:
    """一段管线里像是命令词的词：去掉重定向的目标、选项、VAR= 赋值，只留每个词的最后一段路径。宁可多认，不漏认。"""
    words, redirect = [], False
    for tok in _shell_tokens(text):
        if tok in _REDIRECT_OPS:
            redirect = True
        elif tok in _OPERATORS:
            redirect = False
        elif redirect:
            redirect = False             # 重定向的目标文件：不是命令
        elif tok and tok[0] != "-" and not _ASSIGN_RE.fullmatch(tok):
            words.append(tok.rsplit("/", 1)[-1])
    return words


def _heredoc_ops(line: str, stack: list):
    """这一行里在引号外面、不在注释里的 heredoc 运算符。stack 是引号与 $(…) 的嵌套状态（引号可以跨行，从上一行带过来；
    双引号里的 $(…) 是另一条命令，里面的 heredoc 也算）。返回 (运算符列表, 走完这一行时的 stack)。"""
    found, i, n = [], 0, len(line)
    while i < n:
        state = stack[-1] if stack else None
        c = line[i]
        if c == "\\" and state != "'" and i + 1 < n:
            i += 2
            continue
        if state == "'":
            if c == "'":
                stack.pop()
        elif state == '"':
            if c == '"':
                stack.pop()
            elif line.startswith("$(", i):
                stack.append("cmd")
                i += 2
                continue
            elif c == "`":
                stack.append("`")
        elif state == "`":
            if c == "`":
                stack.pop()
            elif line.startswith("$(", i):
                stack.append("cmd")
                i += 2
                continue
        elif state == "cmd":
            if c == ")":
                stack.pop()
                i += 1
                continue
            if c == "(":
                stack.append("cmd")
            elif c in "'\"`":
                stack.append(c)
            elif c == "<":
                m = _HEREDOC_OP_RE.match(line, i)
                if m:
                    found.append(m)
                    i = m.end()
                    continue
        elif c in "'\"`":
            stack.append(c)
        elif c == "#" and not line[:i].strip():
            break
        elif c == "<":
            m = _HEREDOC_OP_RE.match(line, i)
            if m:
                found.append(m)
                i = m.end()
                continue
        i += 1
    return found, stack


def _pipeline_text(line: str, upto: int) -> str:
    """运算符之前、同一条命令的那一段（上一个分隔符之后）。单引号里的分隔符不算；双引号里只有括号算
    （$(…) 是另一条命令）。"""
    cut, single, double, i = 0, False, False, 0
    while i < upto:
        c = line[i]
        if c == "\\" and not single:
            i += 2
            continue
        if single:
            single = c != "'"
        elif c == "'":
            single = True
        elif c == '"':
            double = not double
        elif c in "()":
            cut = i + 1
        elif c in ";&|" and not double:
            cut = i + 1
        i += 1
    return line[cut:upto]


def _heredoc_kind(pipeline: str) -> str:
    """heredoc 正文算什么：读它的管线里有 shell（bash / sh / zsh、eval、xargs…）→ shell；只有解释器 → interp；
    只有 cat / tee（或 git commit 读提交说明）→ data；拿不准 → shell（按代码算）。"""
    words = _pipeline_words(pipeline)
    if any(w in _SHELL_WORDS for w in words) or _CODE_READER_RE.search(pipeline):
        return "shell"
    if any(_INTERP_WORD_RE.fullmatch(w) for w in words):
        return "interp"
    if words and (all(w in _DATA_SINKS for w in words) or words == ["git", "commit"]):
        return "data"
    return "shell"


def _write_target(pipeline: str) -> str:
    """这条管线把 heredoc 写到哪里（cat > 文件、cat >> 文件、tee 文件）。只认第一个重定向目标；heredoc 运算符后面的
    是结束符标签不是文件。看不出、写到设备上的，返回空串。"""
    toks, redirect, out = _shell_tokens(pipeline), False, ""
    for k, tok in enumerate(toks):
        if tok in ("<<", "<<<"):
            continue
        if tok in _REDIRECT_OPS:
            redirect = True
            continue
        if tok in _OPERATORS:
            redirect = False
            continue
        if redirect:
            redirect, out = False, out or tok
            continue
        if tok.rsplit("/", 1)[-1] == "tee":
            for t in toks[k + 1:]:
                if t in _OPERATORS:
                    break
                if t and t[0] != "-" and not _ASSIGN_RE.fullmatch(t):
                    out = t
                    break
    return "" if out in _DEVICES else out


def _referenced_again(target: str, head: str, skeleton: str, others=()) -> bool:
    """写出的文件在这一条命令里是否又被用到（表头那一行里出现两次，或别的行里出现）。只比文件名最后一段；
    别的 heredoc 自己写出的文件不算（两个目录各写一份 notes.md）。读回、执行分不清时一律按执行算。"""
    if not target:
        return True                    # 不知道写到哪：按会被执行处理
    def strip(s):
        return s.replace("\"", "").replace("'", "")
    needle, flat = target.rsplit("/", 1)[-1], strip(skeleton)
    for other in others:
        flat = re.sub(r"(?<![\w./-])" + re.escape(strip(other)) + r"(?![\w.-])", "", flat)
    seen = strip(head).count(needle)
    return flat.count(needle) > seen or seen >= 2


def _strip_prefix(words: list) -> list:
    """去掉命令词前面的 VAR=x、sudo / timeout 这类前缀命令（连同它们的选项与值）。返回剩下的词，第一个就是命令词。"""
    words = [w for w in words if not _ASSIGN_RE.fullmatch(w)]
    while words and words[0].rsplit("/", 1)[-1] in _WRAPPER_WORDS:
        base = words.pop(0).rsplit("/", 1)[-1]
        valued = 0
        while words and words[0] != "-" and words[0].startswith("-"):
            valued += words[0] in _WRAPPER_VALUE_OPTS.get(base, ())
            words.pop(0)
        positional = _WRAPPER_POSITIONAL.get(base, "")
        if not valued and positional != "":
            while words and (positional is None or re.match(positional, words[0])):
                words.pop(0)
                if positional is None:
                    break
        for _ in range(valued):
            if words:
                words.pop(0)
    return words


def _occurrence_is_code(toks: list, k: int, names: list, line: str) -> bool:
    """文件名在某一行的第 k 个词上出现：这一次提到算不算「当代码用」。toks 是带位置的词；names 是文件名和指向它的变量写法。"""
    tok, start = toks[k][0], toks[k][1]
    before = line[:start]
    for m in re.finditer(r"\$\(", before):                 # 被读进 $(…)：内容会回到命令里
        if _close_paren(line, m.end()) > start:
            return True
    if before.count("`") % 2:                              # 或反引号
        return True
    j, out = k - 1, False
    while j >= 0 and toks[j][0] not in _BOUNDARY_TOKENS:   # 往回到这一小段命令的开头
        j -= 1
    m = k
    while m + 1 < len(toks) and toks[m][0] not in _BOUNDARY_TOKENS:
        out = out or toks[m + 1][0] in (">", ">>", ">|")   # 这一小段把内容重定向出去 = 拷贝
        m += 1
    piped = m < len(toks) and toks[m][0] == "|"
    rest = _strip_prefix([t[0] for t in toks[j + 1:k]])
    if not rest:
        return True                                        # 文件名就在命令位置上：被执行
    word = rest[0].rsplit("/", 1)[-1]
    git_sub = next((w for w in rest[1:] if not w.startswith("-")), None) if word == "git" else None
    if k > 0 and toks[k - 1][0] in ("<", "<<<") and word not in _SAFE_READERS:
        return True                                        # 当标准输入喂给别的命令
    if piped:                                              # 管道后面接的不是只读命令（bash、nc、tee…）：内容被交出去
        n = m + 1
        stage = []
        while n < len(toks) and toks[n][0] not in _BOUNDARY_TOKENS:
            stage.append(toks[n][0])
            n += 1
        nxt = _strip_prefix(stage)
        if not nxt or nxt[0].rsplit("/", 1)[-1] not in _SAFE_READERS:
            return True
    if out:
        return True
    if any(tok == n or tok.endswith("/" + n) for n in names):   # 整个词就是这个文件：它是一条命令的参数
        if word == "git":
            return git_sub not in _SAFE_GIT
        return word not in _SAFE_READERS
    if word in _SAFE_MENTION:                              # 文件名出现在一串文字里（给总线的 JSON、说明）
        return word == "git" and git_sub not in _SAFE_GIT
    return True                                            # 拿不准：按执行算


def _used_as_code(needle: str, skeleton: str, skip_line: int) -> bool:
    """写出的文件在这一条命令的别处有没有被「当代码用」：被执行、被 source、被喂给 shell、被拷贝改名、被读进 $(…)、
    被上传。只是列一下、看几行、算行数、对校验和、改权限，或是出现在 curl 的 JSON 里，不算。
    skip_line 是写它的那一行（表头）。文件经由变量提到（F=路径 … "$F"）也算提到。"""
    aliases = re.findall(r"\b([A-Za-z_]\w*)=\S*" + re.escape(needle), skeleton)
    names = [needle] + ["$" + v for v in aliases] + ["${" + v + "}" for v in aliases]
    for no, line in enumerate(skeleton.split("\n")):
        if no == skip_line or not any(n in line.replace("\"", "").replace("'", "") for n in names):
            continue
        toks = _shell_tokens(line, spans=True)
        for k, (tok, _start, _end) in enumerate(toks):
            if any(n in tok for n in names) and _occurrence_is_code(toks, k, names, line):
                return True
    return False


def _split_heredocs(text: str):
    """把命令拆成 (骨架行, 正文)。骨架行 = [(行文本, 原行号)]；正文每项 {kind, body, head, target, commit, after}：
    after 是它跟在骨架里第几行之后，head 是读它的那一段管线，commit = 表头是 git commit（在读提交说明）。"""
    lines, kept, bodies, stack = text.split("\n"), [], [], []
    i = 0
    while i < len(lines):
        line = lines[i]
        kept.append((line, i))
        i += 1
        ops, stack = _heredoc_ops(line, stack)
        commit = _shell_tokens(line)[:2] == ["git", "commit"]
        for m in ops:
            pipeline = _pipeline_text(line, m.start()) + " " + line[m.end():]
            body = []
            while i < len(lines):
                cur = lines[i]
                i += 1
                if (cur.lstrip("\t") if m.group("dash") else cur).rstrip("\r") == m.group("tag"):
                    break
                body.append(cur)
            bodies.append({"kind": _heredoc_kind(pipeline), "body": "\n".join(body), "head": pipeline,
                           "target": _write_target(pipeline), "commit": commit, "after": len(kept) - 1})
    return kept, bodies


def _close_paren(text: str, start: int) -> int:
    """从 start 起找与 $( 配对的那个右括号的后一位。括号可以嵌套，里面的引号内容跳过。找不到返回文本长度。"""
    depth, quote, i, n = 1, None, start, len(text)
    while i < n:
        c = text[i]
        if c == "\\" and quote != "'":
            i += 2
            continue
        if quote:
            if c == quote:
                quote = None
        elif c in "'\"":
            quote = c
        elif c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if not depth:
                return i + 1
        i += 1
    return n


def _quoted_arg_role(segment: str) -> str:
    """一个引号参数开在「当前这一小段命令」的末尾，看它是什么：shell（bash -c 的代码、eval 的参数、bash 后面的脚本）、
    script（ssh / scp / rsync 后面的主机或远端命令、解释器后面的脚本路径）、interp（python -c / node -e 的代码）、
    data（其余）。"""
    heads = _exec_name_tokens(segment)
    if heads and heads[0] in _REMOTE_TOOLS:
        return "script"
    m = _ROLE_RE.search(segment)
    if not m:
        return "data"
    word, opts = m.group(1), m.group(2).split()
    if word == "eval" or word in _SHELL_WORDS:
        return "shell"
    return "interp" if any(o in _INTERP_CODE_OPTS for o in opts) else "script"


def _mask_quotes(shell_text: str, prod: bool, bodies_at=None) -> tuple:
    """引号里的内容逐字换成「·」，返回 (遮罩文本, 引号里被当作解释器代码的原文)。遮罩文本与入参等长，下标一一对应。
    $(…) 与反引号里的内容会执行，原样保留。
    prod=False：一律遮——用来找没被引号包住的命令分隔符。
    prod=True：按 prod_ops 的口径，开在「内容会被当命令 / 脚本执行」位置的引号参数不遮（见 _quoted_arg_role）；
    所在的行把管道 / && 后面的内容喂给 bash、sh 或 python - 时也不遮；开在 python -c / node -e 后面的遮掉、
    原文放进返回的第二项；整行注释也遮。
    bodies_at = {正文起点: (终点, 类别)}，是 heredoc 正文在 shell_text 里的位置：shell 正文原样保留（里面可能是
    bash 里再嵌 python 的混合写法，引号算谁的说不清——按原文认，和从前一样）；解释器正文整段遮掉，另由 _interp_hit
    只认调起子进程的那一句。"""
    out, code, n = [], [], len(shell_text)
    fed = [bool(_PIPE_SHELL_RE.search(ln)) for ln in shell_text.split("\n")] if prod else []
    bodies_at = bodies_at or {}
    i, ln, seg_start, role = 0, 0, 0, "data"
    while i < n:
        span = bodies_at.get(i)
        if span is not None:                      # heredoc 正文：整段按它的类别处理，不在这一层做引号遮罩
            end, kind = span[0], span[1]
            chunk = shell_text[i:end]
            if kind == "interp":
                out.append("".join(c if c == "\n" else _MASK for c in chunk))
            elif len(span) > 2:                   # 喂给 shell 的正文：里面已经按同一套办法看过一层（见 _build_views）
                out.append(span[2].masked if prod else span[2].qmasked)
            else:
                out.append(chunk)
            ln += chunk.count("\n")
            i = seg_start = end
            continue
        ch = shell_text[i]
        if ch == "\\" and i + 1 < n:
            out.append(shell_text[i:i + 2])
            i += 2
            continue
        if ch in "'\"":
            out.append(ch)
            role = _quoted_arg_role(shell_text[seg_start:i]) if prod else "data"
            raw = role in ("shell", "script") or (prod and role == "data" and fed[ln])
            j = i + 1
            while j < n and shell_text[j] != ch:
                c = shell_text[j]
                if c == "\\" and ch == '"' and j + 1 < n:
                    out.append(shell_text[j:j + 2])
                    j += 2
                    continue
                if ch == '"' and shell_text.startswith("$(", j):
                    k = _close_paren(shell_text, j + 2)
                    out.append(shell_text[j:k])
                    ln += shell_text[j:k].count("\n")
                    j = k
                    continue
                if c == "`":
                    k = shell_text.find("`", j + 1)
                    k = n if k < 0 else k + 1
                    out.append(shell_text[j:k])
                    ln += shell_text[j:k].count("\n")
                    j = k
                    continue
                if c == "\n":
                    ln += 1
                out.append(c if raw or c == "\n" else _MASK)
                j += 1
            if prod and role == "interp":
                code.append(shell_text[i + 1:j])
            if j < n:
                out.append(ch)
            i = j + 1
            continue
        if ch == "`":
            k = shell_text.find("`", i + 1)
            k = n if k < 0 else k + 1
            out.append(shell_text[i:k])
            ln += shell_text[i:k].count("\n")
            i = seg_start = k
            continue
        if prod and ch == "#" and not shell_text[seg_start:i].strip():
            k = shell_text.find("\n", i)
            k = n if k < 0 else k
            out.append(_MASK * (k - i))
            i = k
            continue
        out.append(ch)
        if ch == "\n":
            ln += 1
        if ch in ";&|()\n":
            seg_start = i + 1
        i += 1
    return "".join(out), "\n".join(code)


class CommandViews:
    """一条命令的几种看法（任务 2612160853）。raw 是原文；shell 是把「写进文件的数据」正文换成等长占位之后的命令；
    shell / masked / qmasked 都与 raw 等长、下标一一对应（qmasked 一律遮引号，masked 按 prod_ops 的口径）；
    interp 是解释器代码的原文（heredoc 正文与 -c / -e 参数，含嵌在 shell heredoc 里的）；spans 是每一段
    非数据 heredoc 正文在 raw 里的范围。
    raw_shell（任务 2612181211）：与 raw 等长、逐行对应——骨架行与 heredoc 结束符行原样，数据正文与解释器代码正文
    （python / node 的 heredoc）逐字换成等长占位，喂给 shell 的正文按同一套办法再往下看一层。剩下的只有 shell 层面的
    文字，引号里的内容原样保留。取 Bash 写入目标时在它上面分词：解释器代码里的 > 不是重定向。"""

    def __init__(self, raw, shell, masked, qmasked, interp, spans, interp_extra="", fallback=False):
        self.raw, self.shell, self.masked, self.qmasked = raw, shell, masked, qmasked
        self.interp, self.interp_extra, self.spans, self.fallback = interp, interp_extra, spans, fallback
        self.raw_shell = raw               # 拆不出结构视图（fallback）时就是原文本身


_VIEWS = {}          # 同一条命令只拆一次（钩子一次进程里判定与预授权会各要一次）


def _build_views(raw: str, depth: int = 0) -> CommandViews:
    kept, bodies = _split_heredocs(raw)
    skeleton = "\n".join(ln for ln, _ in kept)
    for b in bodies:
        if b["kind"] != "data":
            continue
        if not b["target"]:
            if not b["commit"]:
                b["kind"] = "shell"         # 没写到文件、也不是在读提交说明：不知道交给谁，按代码算
            continue
        if _referenced_again(b["target"], b["head"], skeleton, [o["target"] for o in bodies if o is not b]) \
                and _used_as_code(b["target"].rsplit("/", 1)[-1], skeleton, b["after"]):
            b["kind"] = "shell"             # 写出的文件在这一条命令里又被当代码用（执行、喂给 shell、拷贝改名…）：正文按代码算
    out, spans, bodies_at, interps, nested, pos = [], [], {}, [], [], 0
    for k, (ln, _) in enumerate(kept):
        out.append(ln)
        pos += len(ln) + 1
        for b in bodies:
            if b["after"] != k or not b["body"]:
                continue
            end = pos + len(b["body"])
            if b["kind"] == "data":
                out.append("".join(c if c == "\n" else _MASK for c in b["body"]))    # 等长占位：各视图与原文下标一一对应
                nested.append((kept[k][1], b, None))
                pos = end + 1
                continue
            head_q, _ = _mask_quotes(b["head"], False)
            remote = bool(_REMOTE_WORD_RE.search(head_q)) and "@" in b["head"]
            spans.append((pos, end, remote))
            if b["kind"] == "shell" and not remote and depth < 3:
                # 喂给 shell 的正文本身又是一段 shell 命令：按同一套办法再看一层——里面再嵌的 python heredoc
                # 就是解释器代码，引号参数是干什么的也按同一套口径认。表头是 ssh 的不递归：那是远端代码，按原文认。
                bodies_at[pos] = (end, "shell", _build_views(b["body"], depth + 1))
                interps.append(bodies_at[pos][2].interp)
            else:
                bodies_at[pos] = (end, b["kind"])
                if b["kind"] == "interp":
                    interps.append(b["body"])
            nested.append((kept[k][1], b, bodies_at[pos][2] if len(bodies_at[pos]) > 2 else None))   # raw_shell 要用：表头的原文行号、正文、下一层
            out.append(b["body"])
            pos = end + 1
    shell = "\n".join(out)
    qmasked, _ = _mask_quotes(shell, False, bodies_at)
    masked, interp_extra = _mask_quotes(shell, True, bodies_at)
    views = CommandViews(raw, shell, masked, qmasked, "\n".join(x for x in interps + [interp_extra] if x), spans, interp_extra)
    views.raw_shell = _raw_shell(raw, nested)
    return views


def _raw_shell(raw: str, nested: list) -> str:
    """与原文等长、逐行对应的「只剩 shell 层面文字」的文本（任务 2612181211）：骨架行与 heredoc 结束符行原样，
    数据正文与解释器代码正文逐字换成等长占位，喂给 shell 的正文换成下一层的同一份（里面的解释器代码已经换好）。
    nested 是 [(表头的原文行号, 正文, 下一层的视图或 None)]，由 _build_views 给。"""
    lines = raw.split("\n")
    for header, piece, below in nested:
        for off, text in enumerate(piece["body"].split("\n"), start=1):
            lines[header + off] = below.raw_shell.split("\n")[off - 1] if below is not None else _MASK * len(text)
    return "\n".join(lines)


def command_views(command) -> CommandViews:
    """一条命令的结构视图。拆不出来 → 原样返回并标 fallback（各处按原文匹配，与从前相同）。"""
    raw = str(command if command is not None else "")
    hit = _VIEWS.get(raw)
    if hit is not None:
        return hit
    try:
        views = _build_views(raw)
    except Exception:  # silent: 命令拆不出结构视图就原样当各个视图去匹配（标 fallback），文本一个字不丢——与加视图之前相同  # noqa: BLE001 命令拆不出结构视图就原样当各个视图去匹配（标 fallback），文本一个字不丢——与加视图之前相同
        views = CommandViews(raw, raw, raw, raw, "", [], "", True)
    if len(_VIEWS) > 32:
        _VIEWS.clear()
    _VIEWS[raw] = views
    return views


def split_remote(command: str) -> list:
    """把命令切成一段一段（没被引号包住的 ; && || | 换行 括号是分界），每段 {text, remote, hosts}。
    remote：这一段里有没被引号包住的 ssh / scp / rsync / sftp，并且带着 用户@主机；hosts 是这一段里出现的全部主机
    （远端命令里再连别的主机也算进来）。heredoc 正文跟着读它的表头算：ssh 主机 'bash -s' <<EOF 的正文是远端代码。"""
    views = command_views(command)
    shell, q = views.shell, views.qmasked
    ranges, start = [], 0
    for k, ch in enumerate(q):
        if ch in ";&|\n()":
            if k > start:
                ranges.append([start, k])
            start = k + 1
    if start < len(q):
        ranges.append([start, len(q)])
    for a, b, remote in views.spans:
        first = next((x for x, r in enumerate(ranges) if r[0] <= a < r[1]), None)
        last = next((x for x, r in enumerate(ranges) if r[0] < b <= r[1]), None)
        if first is None or last is None or last < first:
            continue
        ranges[first][1] = max(ranges[last][1], b)
        del ranges[first + 1:last + 1]
        ranges[first].append(remote)
    parts = []
    for r in ranges:
        text = shell[r[0]:r[1]]
        seg_q = q[r[0]:r[1]]
        comment = bool(re.match(r"\s*#", seg_q))          # 整段是一行注释：里面写的 ssh 不算
        remote = not comment and ((len(r) > 2 and r[2]) or (bool(_REMOTE_WORD_RE.search(seg_q)) and bool(_USER_HOST_RE.search(text))))
        parts.append({"text": text, "remote": remote, "hosts": [] if comment else _USER_HOST_RE.findall(text)})
    return parts


def _exec_name_hit(patterns, masked: str) -> bool:
    """部署脚本或命令的名字（规则里的 exec_name）在遮罩视图里有没有处在被执行的位置。
    本身带扩展名的写法（deploy-sync 点 sh）在任何没被引号包住的词里都认；不带的（prod-deploy）另外认一种：
    紧跟脚本 / 配置扩展名的文件名（prod-deploy.sh、prod_deploy.py、prod-deploy.yml）——当参数交出去的部署脚本。"""
    for tok in _exec_name_tokens(masked):
        if _hit(patterns, tok):
            return True
    for pat in patterns or []:
        pat = str(pat)
        if r"\." in pat:
            if re.search(r"(?<![\w.@-])[\w./@+-]*(?:" + pat + r")(?![\w.-])", masked):
                return True
        elif re.search(r"(?<![\w.-])[\w./@+-]*(?:" + pat + r")\.(?:" + "|".join(_SCRIPT_EXTS) + r")(?![\w.-])", masked):
            return True
    return False


def _interp_hit(patterns, code: str) -> bool:
    """解释器代码（python / node / ruby 的 heredoc 正文或 -c / -e 参数）里，只有调起子进程 / 执行命令的那一句才算
    （subprocess.run(…)、os.system(…)、exec(…) …）；括号没闭合时接着的几行也算这一句。其余的 ssh、部署脚本名
    是写在变量、文档、注释里的文字，不是在执行。列表写法（["ssh", …, "用户@主机"]）另按 _INTERP_LIST_RE 认。"""
    live = False
    for ln in (code or "").split("\n"):
        live = live or bool(_CODE_CALL_RE.search(ln))
        if live and (_hit(patterns, ln) or _INTERP_LIST_RE.search(ln)):
            return True
        if live and ln.count("(") <= ln.count(")"):
            live = False
    return False


def _remote_tool_seen(views: CommandViews) -> bool:
    """兜底的一条不变量：命令里有一段是真的在连远端——没被引号包住的 ssh / scp / rsync / sftp，同一段里带着
    用户@主机（加引号也算）。不看引号参数是干什么的：这几个词只要露在引号外面，就不是文字。"""
    return any(p["remote"] for p in split_remote(views.raw))


def _prod_hit(views: CommandViews, rule: dict) -> bool:
    """prod_ops 命中与否（入参是结构视图，任务 2612160853）：
    ① bash 里的正则（连远端的 ssh / scp / rsync、systemctl）——对「遮了引号的命令」按文本认；对解释器代码只在
       调起子进程的那一句里认（_interp_hit）；另有一条兜底：ssh / scp / rsync 露在引号外面且同段有 用户@主机 就算
       （_remote_tool_seen）；
    ② exec_name 里的正则（部署脚本或命令的名字）——只在被执行的位置认（_exec_name_hit）；对解释器代码同样只在
       调起子进程的那一句里认。
    配置里没写 exec_name 的老写法：bash 里的正则对「遮了引号的命令」按文本认——与从前相比只少了写进文件的
    heredoc 正文、引号里的参数，以及解释器代码里没在调子进程的行。"""
    if views.fallback:
        return _hit(rule.get("bash"), views.raw)
    if _hit(rule.get("bash"), views.masked) or _remote_tool_seen(views):
        return True
    names = rule.get("exec_name")
    if names is None:
        return _interp_hit(rule.get("bash"), views.interp)
    return (_exec_name_hit(names, views.masked)
            or _interp_hit(list(rule.get("bash") or []) + [str(x) for x in names], views.interp))



# ---------------- 凭据类操作的结构判断（Task 2611230863） ----------------
# 判断标准：凭据类操作只在三种情况要问 —— ①值会进入对话/日志 ②值会离开本机 ③凭据文件被改。
# 读本 Agent 自己的检索凭据并只发给本机 11537 的检索服务，三种都不是 → 放行并留痕（log）。
# 实现原则：不看「命令里出现了什么字」，而看「读到的凭据去了哪里」。
_READ_CMDS = {"cat", "less", "more", "head", "tail", "grep", "sed", "awk",
              "strings", "xxd", "base64"}
_CRED_TAIL_RE = re.compile(r"(^|/)05-System/Agent/[^/\s]+/search_cred\.txt$")
_LOOPBACK = ("127.0.0.1:11537", "localhost:11537")
_BARE_SECRET_FILES = {".env", ".netrc", ".pgpass", "id_rsa", ".git-credentials"}
_FORBIDDEN_TRANSPORT = re.compile(r"\b(ssh|scp|rsync|nc|netcat|telnet|ftp|git)\b")
_SAFE_PIPE_TARGETS = {"python3", "python", "jq", "head"}
# 任务 2612181216（守卫规则⑭）：结构化读凭据只认真凭据文件。从前文件名里带 cred / secret / token 就算，
# 于是 grep 一份讲 token 的记事、cat 一个 creds 设计稿都要问。凭据值本身另按字面量拦（_cred_value_hits）。
_STRONG_CRED_RE = re.compile(
    r"^(\.env(\.[\w-]+)?|\.netrc|\.pgpass|\.git-credentials|id_(rsa|dsa|ecdsa|ed25519)"
    r"|.*\.(pem|key|p12|pfx)"
    r"|(creds?|credentials|secrets?|tokens?)\.(json|ya?ml|txt|ini|cfg|conf))$", re.I)
_CRED_VALUE_RES = (
    re.compile(r"\bcred_[0-9a-f]{12,}\b"),                                    # NEXUS 派单凭据与检索凭据
    re.compile(r"\bsk-[A-Za-z0-9_-]{20,}"),                                    # 接口键（OpenAI / Anthropic 一类）
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),                                       # AWS 访问键编号
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}\b"),                             # GitHub 令牌
    re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}"),                             # Slack 令牌
    re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"),   # JWT
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),                         # 私钥块
)


def _is_cred_path(tok: str) -> bool:
    """参数像不像「真凭据文件路径」：.env/.netrc/.pgpass/id_rsa 这类完整文件名，或带目录的强凭据文件名
    （*.pem / *.key / *.p12 / *.pfx / creds.json / credentials.yaml / tokens.txt，见 _STRONG_CRED_RE）。
    名字里只是带着 cred / token 字样的普通文件（设计稿、统计脚本、记事）不算；公钥（*.pub）不算（任务 2612181216）。"""
    a = str(tok).strip("\"'")
    base = a.rsplit("/", 1)[-1]
    if base.endswith((".pub", ".example", ".sample", ".template")):
        return False                # 公钥与样例文件里没有凭据
    if a in _BARE_SECRET_FILES or base in _BARE_SECRET_FILES or base.startswith(".env"):
        return True
    if "/" not in a:
        return False
    return bool(_CRED_TAIL_RE.search(a) or _STRONG_CRED_RE.match(base))


def _cred_value_hits(text) -> list:
    """文本里以字面量出现的真实凭据值，返回命中的样式序号列表（空 = 没有）。只认高置信度的固定形状：
    散列、md5、提交号这类十六进制串不算；派单回执用的 ack- 键不算（任务书里要求照抄执行的那条 ACK 命令）。"""
    if not text:
        return []
    return [i for i, rx in enumerate(_CRED_VALUE_RES) if rx.search(text)]


CRED_VALUE_WHY = ("命令或要写的内容里带着真实凭据值的字面量（凭据专用通道：凭据只经封装的检索 / 回调命令使用，"
                  "值不进命令文本、不进对话）。")


def credential_rewrite_hint(command: str) -> str:
    """凭据值命中时追加到拦截提示里的「改用什么」（任务 2612251444 第二层防呆，用户 12-28 批准）。

    为什么文档防不住：MEM#151791 早就写着凭据字面量严禁拼进命令文本，拿到注册响应回显的全值的人第一反应还是把它拼进去
    ——文档知道，手不知道。所以拦下的那一刻就把正路写到提示里：按被拦命令的形状给精确的封装命令。
    只按命令文本判形状、不解析凭据；建议里的命令不含任何凭据值。检索形状→统一检索命令（凭据由脚本读静态检索凭据文件
    或副本头部）；回调 / 校验形状→统一回调命令（凭据由脚本读副本头部）；别的形状两条都列。
    """
    c = str(command or "")
    low = c.lower()
    is_search = ("/search" in low and "11537" in c) or ("x-credential" in low and "search" in low)
    is_callback = ("/callback" in low and "19998" in c) or "verify_credential" in c
    if is_search:
        return ("\n改用什么（不要把凭据值写进命令）：检索用统一命令 "
                "`bash 05-System/自动化脚本/nexus-mem-search.sh \"<关键词>\" <top_k> [--dispatch-copy <任务书副本>]`"
                "——凭据由脚本从 05-System/Agent/<名>/ 下的静态检索凭据文件或副本头部读，值不进命令文本；"
                "register 响应里的检索凭据只是尾 4 位掩码，不能当凭据用。")
    if is_callback:
        return ("\n改用什么（不要把凭据值写进命令）：回调与凭据校验都走统一命令 "
                "`bash 05-System/自动化脚本/nexus-callback.sh <任务号> <任务书副本> <started|progress|done|failed|need_decision> \"<摘要>\" '[files]'`"
                "——派单凭据由脚本从副本头部读并随请求发出，HTTP 200 即凭据有效；值不进命令文本。")
    return ("\n改用什么（不要把凭据值写进命令）：检索用 `nexus-mem-search.sh`、回调与凭据校验用 `nexus-callback.sh`"
            "（都在 05-System/自动化脚本/，凭据由脚本读静态检索凭据文件或副本头部）；别的用途先问主控。")


def _read_cred_files(command: str) -> list:
    """找出「真正去读凭据类文件」的位置：返回 [(变量名或None, 路径, 所在行)]。

    只认两种形态：① 行首 `VAR=…`（或裸命令）带着真实读命令；② 行内嵌在 `$( … )` 里的读命令。
    出现在 Python 源码、字符串字面量、注释里的字面量不算 —— 它们不是「被执行的首词」。
    """
    hits = []
    for raw in (command or "").splitlines():
        line = raw.strip()
        if not line:
            continue
        var, body = None, line
        m = re.match(r"^(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)=(.*)$", line)
        if m:
            var, body = m.group(1), m.group(2)
        core = body.strip()
        if core.startswith("$(") and core.endswith(")"):
            core = core[2:-1].strip()
        toks = core.replace("(", " ").replace(")", " ").split()
        while toks and "=" in toks[0] and not toks[0].startswith("-"):
            toks = toks[1:]
        path = None
        if toks and toks[0].strip("\"'") in _READ_CMDS:
            for a in toks[1:]:
                if a.startswith("-"):
                    continue
                if _is_cred_path(a):
                    path = a.strip("\"'")
                    break
        if path:
            hits.append((var, path, line))
            continue        # 本行已有结论，不再扫 $()，避免同一处读被算两次
        for mm in re.finditer(r"\$\(([^()]*)\)", line):
            stoks = mm.group(1).strip().split()
            if not stoks or stoks[0].strip("\"'") not in _READ_CMDS:
                continue
            for a in stoks[1:]:
                if a.startswith("-"):
                    continue
                if _is_cred_path(a):
                    hits.append((None, a.strip("\"'"), line))
                    break
            break
    return hits


def _var_uses(command: str, var: str) -> list:
    pat = re.compile(r"\$\{?" + re.escape(var) + r"\}?")
    return [ln for ln in (command or "").splitlines() if pat.search(ln)]


def _cred_header_values(line: str) -> list:
    return [m.group(2) for m in re.finditer(r"-H\s+(['\"])X-Credential:\s*([^'\"]*)\1", line)]


def _var_only_in_cred_header(line: str, var: str) -> bool:
    pat = re.compile(r"\$\{?" + re.escape(var) + r"\}?")
    leftover = line
    for m in re.finditer(r"-H\s+(['\"])X-Credential:\s*([^'\"]*)\1", line):
        leftover = leftover.replace(m.group(0), " ")
    return not pat.search(leftover)


def _curl_output_ok(line: str) -> bool:
    """curl 的输出只能直出，或接 python3/jq/head 这类格式化；不许写文件、不许 tee。"""
    if re.search(r"\btee\b", line):
        return False
    if re.search(r"(?<![0-9&])>\s*[^\s|&]", line):
        return False
    m = re.search(r"\|\s*([\w./-]+)", line)
    if not m:
        return True
    return Path(m.group(1)).name in _SAFE_PIPE_TARGETS


def _network_loopback_only(command: str) -> bool:
    """命令里出现的网络地址只能是本机 11537；出现别的 http(s) 或 host:port 就不满足。"""
    urls = re.findall(r"https?://[^\s\"')\]]+", command or "")
    for u in urls:
        if not any(host in u for host in _LOOPBACK):
            return False
    for host, _port in re.findall(r"\b([a-zA-Z0-9][\w.-]*):(\d{2,5})\b", command or ""):
        if f"{host}:{_port}" not in _LOOPBACK:
            return False
    return not _FORBIDDEN_TRANSPORT.search(command or "")


_LOCAL_SERVICE_HOSTS = ("127.0.0.1", "localhost")
_LOCAL_SERVICE_PORTS = (11537, 19998)      # 只认本机的知识库（:11537）与消息总线（:19998）；别的本机端口可能是代理，会把请求转出去
_URL_RE = re.compile(r"https?://[^\s\"')\]]+")      # 取地址的写法与 _network_loopback_only 里相同；那个函数管凭据，不动
_HOST_PORT_RE = re.compile(r"\b([a-zA-Z0-9][\w.-]*):(\d{2,5})\b")


def _url_host_port(url: str):
    """URL 里的（主机名, 端口）。地址或端口写得不合规矩返回 (None, None)，下面按「不是本机服务」处理。"""
    try:
        parts = urlsplit(url)
        return parts.hostname, parts.port
    except ValueError:                  # silent: 坏地址不用记日志，返回空值就会被当成不是本机服务
        return None, None


def _money_loopback_only(command: str) -> bool:
    """钱字面词命中，但这条命令的网络目的地只有本机的知识库（:11537）与消息总线（:19998）→ 放行留痕。
    业务理由：钱字面词只是发给这两个本机服务的文字（比如经验里写到 alipay 模块），不花钱也不出网，不是支付操作。
    （MEM#120167：按风险追值的去向，不看字面。）
    只认这两个端口：别的本机端口可能是代理，会把请求转发到外面。
    至少要有一个目的地才降级：命令里看不到任何地址的（比如支付工具的命令行）维持原来的 ask。"""
    command = command or ""
    found = [_url_host_port(u) for u in _URL_RE.findall(command)]
    found += [(h, int(p)) for h, p in _HOST_PORT_RE.findall(command)]
    return (bool(found) and all(h in _LOCAL_SERVICE_HOSTS and p in _LOCAL_SERVICE_PORTS for h, p in found)
            and not _FORBIDDEN_TRANSPORT.search(command))


def _money_literal_hit(rule: dict, command: str) -> bool:
    """命中的是不是只有钱字面词。money_or_creds 的第一条模式是钱字面词（alipay/支付……），
    后面几条（钥匙串、口令、ssh-add）是动凭据的操作，它们也命中时不降级。"""
    patterns = rule.get("bash") or []
    return _hit(patterns[:1], command) and not _hit(patterns[1:], command)


# ---------------- 钱字面词的拆分判定 + 费用帽（任务 2612181216，守卫规则⑭）----------------
# 用户 2026-12-20 09:5x 裁定：带钱字面词（alipay / 支付 / billing ……）的命令分两类——
#   不是花钱操作：钱字面词只在数据位置（检索词、提交说明、python -c 的代码、解释器 heredoc 里的字符串）。从前也要问，
#     误拦的都是这类。→ 不命中（与不沾钱的命令相同，连 log 都不记）。
#   花钱操作：钱字面词在操作位置（没被引号包住的参数、交给别的 shell 执行的引号参数、网址里），或命令带着地址 / 联网工具
#     （curl、ssh、nc 这些）而全文里有它——发往网络的请求体是操作的一部分。→ 看费用帽：
#     帽内放行并留痕（log，说明 cost_cap_auto）；超帽，或帽读不到（没有在跑的任务、任务记录读不出）→ 照旧 ask。
# 拆不出结构视图（fallback）时按原文算命中，再交给费用帽——看不出位置，但帽是硬的。
# 费用帽的数据都在本机文件里，钩子进程不查总线：当前任务号取任务上下文文件（路径由共享包 nexusos_common.anchors 的
# task_context_file 给，文件名前缀只在那里定义），已花与任务书路径取任务台账记录，帽取任务书 frontmatter 的 budget_usd
# （没写按 COST_CAP_DEFAULT_USD，与派单守护进程、巡检里的 DEFAULT_COST_BUDGET_USD 同值）。记录里的已花只在回调时更新，是下界。
COST_CAP_DEFAULT_USD = 2.0
COST_CAP_AUTO = "cost_cap_auto"


_NET_TOOL_RE = re.compile(r"\b(ssh|scp|sftp|rsync|nc|netcat|telnet|ftp|curl|wget)\b")


def _money_at_operation(rule: dict, views) -> bool:
    """钱字面词在不在操作位置：在结构视图的 masked 上（数据位置的引号内容已遮掉）命中，或命令里的网址带钱字面词；
    命令里有地址或联网工具（curl / ssh / nc 这些）时按全文认——发往网络的数据是操作的一部分，数据位置的豁免只给不出网的操作。"""
    patterns = (rule.get("bash") or [])[:1]
    urls = _URL_RE.findall(views.raw)
    if _hit(patterns, views.masked) or any(_hit(patterns, u) for u in urls):
        return True
    return bool(urls or _HOST_PORT_RE.search(views.raw) or _NET_TOOL_RE.search(views.raw)) \
        and _hit(patterns, views.raw)


def _nexus_home_dir() -> Path:
    raw = os.environ.get("NEXUS_HOME", "").strip()
    home = Path(raw).expanduser() if raw and Path(raw).expanduser().is_absolute() else Path.home() / ".nexus"
    return home


def _current_task_id(agent: str):
    """某个执行者当前在做哪张单（任务上下文文件里记的任务号）；没有上下文文件、读不出、或钩子跑在没装共享包的解释器下返回 None。"""
    if not agent:
        return None
    try:
        # 用到才导入：守卫自己的判定不依赖共享包，读不到帽就照旧问
        from nexusos_common.anchors import task_context_file
        task_id = task_context_file(agent).read_text(encoding="utf-8").strip()
    except Exception:  # silent: 没有任务上下文文件（或读不了）就当没有当前任务，费用帽与申请合并都按「读不到」处理  # noqa: BLE001
        return None
    return task_id or None


def _task_book_budget_usd(task_path) -> float:
    """任务书 frontmatter 里声明的 budget_usd（与 dispatch/main.py 的 _read_task_budget_usd 同一口径）；没写或写得不对返回 None。"""
    try:
        p = Path(task_path)
        if p.is_dir():
            p = p / "task.md"
        with open(p, "r", encoding="utf-8") as f:
            head = [next(f, "") for _ in range(30)]
    except Exception:  # silent: 任务书读不了（路径是空的、文件不在）就当没声明，走缺省帽  # noqa: BLE001
        return None
    if not head or head[0].strip() != "---":
        return None
    for line in head[1:]:
        s = line.strip()
        if s == "---":
            break
        if s.startswith("budget_usd:"):
            try:
                val = float(s.split(":", 1)[1].strip())
            except ValueError:
                return None
            return val if val > 0 else None
    return None


def _current_task_record(agent: str):
    """执行者当前任务在台账里的记录 (任务号, 记录)；没有当前任务、记录读不出或不在跑返回 None。"""
    task_id = _current_task_id(agent)
    if not task_id:
        return None
    try:
        raw = os.environ.get("NEXUS_XDR_TASK_DIR", "").strip()
        d = Path(raw).expanduser() if raw and Path(raw).expanduser().is_absolute() else _nexus_home_dir() / "xdr" / "tasks"
        rec = json.loads((d / f"{task_id}.json").read_text(encoding="utf-8"))
    except Exception:  # silent: 任务记录读不到（不在、不是 JSON）→ None，费用帽与申请合并都按「读不到」处理  # noqa: BLE001
        return None
    if not isinstance(rec, dict) or rec.get("status") not in ("PENDING", "RUNNING"):
        return None
    return task_id, rec


def current_task_started(agent: str):
    """执行者当前任务的开跑时刻（epoch 秒）；读不到返回 None。给申请合并判「同任务」用：只并入这张单开跑之后提的申请。"""
    got = _current_task_record(agent)
    if not got:
        return None
    return _epoch(got[1].get("started") or "") or None      # 没记开跑时刻（或写坏了）→ None，调用方不合并


def task_cost_budget(agent: str):
    """当前任务的费用帽 (帽, 已花, 任务号, 帽来源)。没有在跑的任务、任务记录或已花读不出 → None（调用方照旧 ask）。"""
    got = _current_task_record(agent)
    if not got:
        return None
    task_id, rec = got
    spent = rec.get("cost_so_far")
    if isinstance(spent, bool) or not isinstance(spent, (int, float)):
        return None
    cap = _task_book_budget_usd(rec.get("task_path") or "")
    return (cap or COST_CAP_DEFAULT_USD, float(spent), task_id, "task_book" if cap else "default")


def cost_cap_action(agent: str):
    """花钱命令按费用帽定动作，返回 (动作, 说明)：帽内 (log, cost_cap_auto …)；超帽或帽读不到 (ask, None)。"""
    budget = task_cost_budget(agent)
    if budget is None:
        return "ask", None
    cap, spent, task_id, source = budget
    if spent >= cap:
        return "ask", None
    return "log", (f"{COST_CAP_AUTO} cap={cap:g} spent={spent:.2f} task={task_id} cap_from={source}")


def _cred_action(command: str, rule: dict):
    """返回 "log"（只发本机检索服务，放行留痕）或 "ask"（三种情况之一）。None=没读到凭据。"""
    reads = _read_cred_files(command)
    if not reads:
        return None
    if not _network_loopback_only(command):
        return "ask"
    for var, path, line in reads:
        if not _CRED_TAIL_RE.search(path):
            return "ask"            # 读的不是本 Agent 的检索凭据
        if var:
            for use in _var_uses(command, var):
                if "curl" not in use:
                    return "ask"     # 凭据变量在本机检索之外被用到
                if not _var_only_in_cred_header(use, var):
                    return "ask"     # echo/printf/拼串/写文件/别的头
                if not _curl_output_ok(use):
                    return "ask"
        else:
            if "curl" not in line:
                return "ask"
            if not any(path.split("/")[-1] in v or path in v for v in _cred_header_values(line)):
                return "ask"         # 单行写法：读出来的值不在 X-Credential 头里
            if not _curl_output_ok(line):
                return "ask"
    return "log"


# ---------------- Bash 写入目标（任务 2612181211，未决池 #2017、#3092）----------------
# 规则的路径通配从前只与编辑工具传来的文件路径比对：Bash 里 cp、mv、重定向、tee、sed -i、python 的写调用落到受保护路径不命中。
# 这里从命令里取「处在写入位置上的路径」。命令里出现受保护路径不等于在写它——读文件、grep、执行薄壳、派单路径、写进文件的
# heredoc 正文都是数据，不算。只认下面这几种写得出的形态；认不出目标的一律放过（与加这一段之前相同），宁可漏、不误拦
# （MEM#149636、MEM#149638）。申请照旧按命令全文算指纹：「批准后重试放行一次」不受影响。
_WRITE_REDIRECTS = frozenset({">", ">>", ">|"})       # 写文件的重定向；< <& 与 heredoc 运算符不写文件
_SEGMENT_OPS = _OPERATORS | {"|"}                      # 简单命令的分界：没被引号包住的 ; & && || | ( ) ` 和换行
_COPY_LIKE = frozenset({"cp", "mv", "install"})        # 末参数（或 -t 的值）是写入目标
_COPY_VALUE_OPTS = frozenset({"-t", "-S", "-o", "-g", "-m", "-Z", "--target-directory", "--suffix", "--owner",
                              "--group", "--mode", "--context"})   # 这些选项后面还跟一个值，值不是操作数
_SED_VALUE_OPTS = ("-e", "-f", "--expression", "--file")           # sed 的脚本 / 脚本文件，不是要改的文件


def _write_commands(text: str) -> list:
    """shell 文本里的一条条简单命令：每项 (去掉了重定向目标的词, 写重定向的目标)。分界是没被引号包住的 ; & && || | ( ) ` 与换行。
    引号里的运算符是词不是运算符（grep ">" 文件 不是重定向）；heredoc 运算符后面的结束符标签不是文件；>& 接数字是描述符复制
    （2>&1）、接别的才是写文件。不求全，够用。"""
    toks = _shell_tokens(text, spans=True)
    cmds, words, targets, pending = [], [], [], None
    for tok, start, end in toks:
        literal = text[start:end] == tok          # 运算符与没加引号的词，原文就是词自己；带引号或转义拼出来的词原文不等于词
        if literal and (tok in _SEGMENT_OPS or tok in _REDIRECT_OPS):
            pending = None                        # 上一个重定向没等到目标（>(… 进程替换一类）：不算写文件
            if tok in _SEGMENT_OPS:
                if words or targets:
                    cmds.append((words, targets))
                words, targets = [], []
            elif tok == ">&":
                pending = "fd-or-file"
            else:
                pending = tok
            continue
        if pending is not None:
            if pending in _WRITE_REDIRECTS or (pending == "fd-or-file" and not tok.isdigit()):
                targets.append(tok)
            pending = None                        # 普通重定向的目标、heredoc 的结束符标签：不是写文件
            continue
        words.append(tok)
    if words or targets:
        cmds.append((words, targets))
    return cmds


def _copy_target(args: list) -> list:
    """cp / mv / install 的写入目标：-t 或 --target-directory= 给的目录，否则最后一个操作数（多个来源时它就是目标目录）。
    选项与选项的值都不算操作数。"""
    target, operands = "", []
    i = 0
    while i < len(args):
        a = args[i]
        if a.startswith("--target-directory="):
            target = a.split("=", 1)[1]
        elif a in _COPY_VALUE_OPTS:
            if a in ("-t", "--target-directory") and i + 1 < len(args):
                target = args[i + 1]             # 目标目录用选项给的时候，操作数全是来源
            i += 2                                # 选项和它后面的值
            continue
        elif not a.startswith("-"):
            operands.append(a)
        i += 1
    return [target or (operands[-1] if operands else "")]


def _sed_targets(args: list) -> list:
    """sed -i 要改的文件。带 -i（含 -i.bak、-Ei、--in-place）才算写文件；脚本用 -e / -f 给的时候操作数全是文件，
    否则第一个操作数是脚本、其余才是文件（BSD 的 sed -i '' 会把空串那个参数吞掉，剩下的形状与此相同）。"""
    inplace = any(a == "--in-place" or a.startswith("--in-place=")
                  or (a.startswith("-") and not a.startswith("--") and "i" in a[1:]) for a in args)
    if not inplace:
        return []
    has_script_opt, operands = False, []
    i = 0
    while i < len(args):
        a = args[i]
        if a in _SED_VALUE_OPTS:
            has_script_opt = True
            i += 2
            continue
        if a.startswith(("--expression=", "--file=")):
            has_script_opt = True
        elif not a.startswith("-"):
            operands.append(a)
        i += 1
    if not has_script_opt and operands:
        operands = operands[1:]
    return operands


_ASSIGN_RE = re.compile(r"""(?:^|(?<=[\s;&|(]))(?:export[ \t]+)?([A-Za-z_][A-Za-z0-9_]*)=("[^"]*"|'[^']*'|[^\s;&|()<>]+)""")
_VAR_REF_RE = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)")
UNRESOLVED_TARGET = "\u300cunresolved\u300d"     # 写入目标引用了「赋了值但认不出」的变量：带这个前缀，classify_ex 单独按 nexus_config 问
UNRESOLVED_WHY = ("写入目标里引用了同一条命令里赋了值、但守卫认不出的变量（变量中转）：请把目标路径写成字面量再试。"
                  "守卫按命令文本匹配，认不出变量里的路径——2026-12-30 20:45 一次写入就这样绕了过去，宁可多问一次。")


def _shell_assignments(text: str) -> dict:
    """命令文本里的变量赋值 {名字: 值}。值是引号里的或裸的字面量（不含 $、反引号、命令替换）才认得出；
    赋的是别的变量、命令替换这类认不出的记 None——用到它的写入目标按「变量中转」处理（任务 2612300128）。"""
    out = {}
    for m in _ASSIGN_RE.finditer(text or ""):
        raw = m.group(2)
        quote = raw[0] if raw[:1] in("\"", "'") else ""
        body = raw[1:-1] if quote and len(raw) >= 2 and raw.endswith(quote) else raw
        out[m.group(1)] = body if "$" not in body and "`" not in body else None
    return out


def _resolve_write_targets(targets: list, assigns: dict) -> list:
    """把写入目标里的 $名 / ${名} 换成同一条命令里赋的字面量（REAL=/x; cp a "$REAL/b" → /x/b）。
    守卫按命令文本匹配，路径藏进变量它就认不出（2026-12-30 20:45 实证一次）；这一步补上。
    引用了「赋了值但认不出」的变量的目标加前缀标记，宁可多问一次；命令里没赋过值的环境变量（$TMPDIR 之类）原样不动。"""
    out = []
    for t in targets:
        resolved = _VAR_REF_RE.sub(lambda m: m.group(0) if not isinstance(assigns.get(m.group(1) or m.group(2)), str)
                                  else assigns[m.group(1) or m.group(2)], t)
        unresolved = {m.group(1) or m.group(2) for m in _VAR_REF_RE.finditer(resolved)}
        if any(name in assigns for name in unresolved):
            resolved = UNRESOLVED_TARGET + resolved
        out.append(resolved)
    return out


def _shell_write_targets(text: str) -> list:
    """shell 层面的写入目标：重定向、cp / mv / install、tee、sed -i、dd of=。sudo / timeout / VAR=x 这类前缀照 _strip_prefix 去掉。
    目标里的变量按同一条命令里的赋值展开（_resolve_write_targets）。"""
    out, assigns = [], _shell_assignments(text)
    for words, redirects in _write_commands(text):
        out.extend(t for t in redirects if t and t not in _DEVICES)
        while words and (words[0] in _KEYWORD_WORDS or words[0] in ("{", "}")):
            words.pop(0)
        rest = _strip_prefix(words)
        if not rest:
            continue
        name, args = rest[0].rsplit("/", 1)[-1], rest[1:]
        if name in _COPY_LIKE:
            out.extend(_copy_target(args))
        elif name == "tee":
            out.extend(a for a in args if not a.startswith("-"))
        elif name == "sed":
            out.extend(_sed_targets(args))
        elif name == "dd":
            out.extend(w[3:] for w in words if w.startswith("of=") and len(w) > 3)   # of= 长得像变量赋值、会被 _strip_prefix 滤掉，从原词取
    return _resolve_write_targets([t for t in out if t], assigns)


_PY_SECOND_ARG = frozenset({("shutil", "copy"), ("shutil", "copy2"), ("shutil", "copyfile"), ("shutil", "copytree"),
                            ("shutil", "move"), ("os", "rename"), ("os", "replace"), ("os", "link"), ("os", "symlink")})
_PY_WRITE_CALL_RE = re.compile(r"\b(?:copy\w*|move|rename|replace|link|symlink|open|write_text|write_bytes)\s*\(")


def _literal(node):
    """AST 节点是字符串字面量时给它的值，否则 None（变量、拼接、函数调用的结果一律认不出）。"""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _arg(call, index, keyword):
    """调用第 index 个位置参数，没有就找叫 keyword 的关键字参数；都不是字符串字面量返回 None。"""
    if len(call.args) > index:
        return _literal(call.args[index])
    for kw in call.keywords:
        if kw.arg == keyword:
            return _literal(kw.value)
    return None


def _python_write_targets(code: str) -> list:
    """python 代码里的写调用落到哪些字面量路径：shutil.copy / move、os.rename / replace 的第二个参数，
    open(路径, 写模式)，Path(路径).write_text / write_bytes。只认字符串字面量；代码不是 python（解析不了）就当认不出。"""
    if not code or not _PY_WRITE_CALL_RE.search(code):
        return []
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError):     # silent: 不是 python（node、ruby 的 heredoc 混在同一段里）就认不出写入目标，放过——宁可漏、不误拦
        return []
    out = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Attribute):
            if isinstance(func.value, ast.Name) and (func.value.id, func.attr) in _PY_SECOND_ARG:
                out.append(_arg(node, 1, "dst"))
                continue
            if func.attr in ("write_text", "write_bytes") and isinstance(func.value, ast.Call) \
                    and isinstance(func.value.func, ast.Name) and func.value.func.id == "Path" and func.value.args:
                out.append(_literal(func.value.args[0]))
                continue
        is_open = (isinstance(func, ast.Name) and func.id == "open") or (
            isinstance(func, ast.Attribute) and func.attr == "open" and isinstance(func.value, ast.Name)
            and func.value.id == "io")
        if is_open:
            path, mode = _arg(node, 0, "file"), _arg(node, 1, "mode") or "r"
            if path and any(c in mode for c in "wax+"):
                out.append(path)
    return [t for t in out if t]


def command_write_targets(command=None, views=None) -> list:
    """一条 Bash 命令把文件写到了哪里（去重后的路径列表；空列表 = 没认出写入目标）。shell 层面的在结构视图的 raw_shell 上取
    （数据正文与解释器代码已换成占位，见 CommandViews），解释器代码（views.interp）另按 python 的写调用取。
    拆不出结构视图时 raw_shell 就是原文，与各处按原文匹配的口径相同。"""
    if views is None:
        views = command_views(command) if command else None
    if views is None:
        return []
    targets = _shell_write_targets(views.raw_shell) + _python_write_targets(views.interp)
    return list(dict.fromkeys(targets))


def _write_target_hit(patterns, target: str) -> bool:
    """写入目标碰不碰得上规则的路径通配：按 _path_hit 的几种写法比；目标是个目录（带尾斜杠，或磁盘上真是目录）时，
    目录下的任何一个文件都算——cp / mv 多个来源时末参数就是目录。"""
    if target.startswith(UNRESOLVED_TARGET):      # 变量中转的目标不走路径通配（认不出路径），由 classify_ex 单独按 nexus_config 问
        return False
    forms = _path_forms(target)
    if target.endswith("/") or any(os.path.isdir(f) for f in forms):
        forms = forms + [f + "/_" for f in forms]
    return any(p and fnmatch.fnmatchcase(form, p) for p in (patterns or []) for form in forms)


def classify_ex(command=None, path=None, cfg=None, agent=None, content=None):
    """返回 (规则编号, 动作, 说明)。动作 "log" 时说明为 mem_search_loopback、local_loopback_write 或 cost_cap_auto（放行留痕的理由）。
    路径规则比对两处：path（编辑工具传来的文件路径）与 Bash 命令里处在写入位置上的路径（command_write_targets，任务 2612181211）。
    agent（任务 2612181216）：花钱命令按这个执行者当前任务的费用帽定动作；不给 agent 就读不到帽，花钱命令照旧 ask。
    content（任务 2612181216）：编辑 / 写入工具要写进文件的文字，里面带着真实凭据值的字面量时拦下。"""
    cfg = cfg if cfg is not None else load_config()
    # 2612181169：明文口令最先判，按命令全文——结构视图会遮掉的 heredoc 正文也算，因为台账记的是全文。
    # 命里就直接拒，不生成可批的申请（正路写在说明里，守卫的提示原样带给用户）。
    if command and plaintext_pass_hits(command):
        return PLAINTEXT_PASS_RULE, "deny", PLAINTEXT_PASS_WHY
    # 2612181216：真实凭据值的字面量出现在命令全文或要写的内容里 → 问（凭据专用通道；按全文判，不看位置）
    if _cred_value_hits(command) or _cred_value_hits(content):
        return "money_or_creds", "ask", CRED_VALUE_WHY
    found = []
    # 2612160853：命令先过结构视图——写进文件、这一条命令里不再被执行的 heredoc 正文不参与匹配（任务书、记事里
    # 写着 rm / ssh / 部署脚本名，不是在执行它）。各条规则照旧按正则认剩下的文本；prod_ops 另按「实际在执行」认。
    views = command_views(command) if command else None
    if views:
        command = views.shell
    # 2612181211：Bash 命令里处在写入位置上的路径也套路径规则——从前只比编辑工具传来的路径，cp / mv / 重定向写受保护路径不命中
    write_targets = command_write_targets(views=views) if views else []
    for rule in cfg.get("rules") or []:
        rid, action = rule.get("id"), rule.get("action", "ask")
        if command:
            if _hit(rule.get("never_ask_bash"), command):
                continue
            if rid == "git_push" and _hit(rule.get("bash"), command):
                found.append((rid, _push_action(command, rule), None))
            elif rid == "prod_ops":      # 这一条由结构视图说了算，不再掉到下面按文本兜底（否则遮掉的引号参数又被比回来）
                if _prod_hit(views, rule):
                    found.append((rid, _prod_action(command, rule), None))
            elif rid == "money_or_creds" and _read_cred_files(command):
                _ca = _cred_action(command, rule) or "ask"
                found.append((rid, _ca, "mem_search_loopback" if _ca == "log" else None))
            elif rid == "money_or_creds" and _money_literal_hit(rule, command):
                if _money_loopback_only(command):
                    found.append((rid, "log", "local_loopback_write"))    # 钱字面词只是发给本机服务的文字，不是花钱操作
                elif views.fallback or _money_at_operation(rule, views):
                    # 2612181216：钱字面词在操作位置（或拆不出结构视图）才算花钱命令，按费用帽定；数据位置的不命中
                    found.append((rid, *cost_cap_action(agent)))
            else:
                # money_or_creds 的钱字面词那一条已在上面按位置判过，这里只剩钥匙串 / 口令 / ssh-add 几条
                _pats = (rule.get("bash") or [])[1:] if rid == "money_or_creds" else rule.get("bash")
                if _hit(rule.get("deny_bash"), command):
                    found.append((rid, "deny", None))
                elif _hit(rule.get("local_log_bash"), command):
                    found.append((rid, "log", None))
                elif _hit(_pats, command):
                    found.append((rid, action, None))
        if (path and _path_hit(rule.get("paths"), path)) \
                or any(_write_target_hit(rule.get("paths"), t) for t in write_targets):
            found.append((rid, action, None))
    # 写入目标引用了「赋了值但认不出」的变量（变量中转，任务 2612300128）：别的规则没拦时按 nexus_config 问——
    # 守卫认不出变量里的路径，宁可多问一次；deny 类命中照旧以 deny 为准
    if any(t.startswith(UNRESOLVED_TARGET) for t in write_targets) and not any(a == "deny" for _, a, _ in found):
        rule = next((r for r in cfg.get("rules") or [] if r.get("id") == "nexus_config"), None)
        if rule is not None:
            found.append(("nexus_config", rule.get("action", "ask"), UNRESOLVED_WHY))
    if not found:
        return None, None, None
    rid, action, note = max(found, key=lambda x: SEVERITY.get(x[1], 0))
    return rid, action, note

def classify(command=None, path=None, cfg=None):
    """返回 (规则编号, 动作)；不命中返回 (None, None)。多条命中取最严（deny>ask>log）。

    真正的判定在 classify_ex；这里保留二元组签名给既有调用方/测试用。
    """
    rid, action, _note = classify_ex(command=command, path=path, cfg=cfg)
    return rid, action



# ---------------- 批准后重试放行一次（Task 2611230872） ----------------
def command_fingerprint(agent: str, command: str) -> str:
    """命令指纹：对「Agent 名 + 换行 + 命令全文」算 SHA-256 取前 16 位。

    覆盖被拦命令的完整文本——命令有任何改动都算另一条（不做归一化/模糊匹配）。
    编码前先过 safe_text（任务 2612132156）：带孤立代理项的文本编不了码，从前在这里抛 UnicodeEncodeError，
    钩子按「失败一律放行」把它放过去；规范化之后算出的指纹等于「同一文本换成 U+FFFD 之后」的指纹。
    """
    raw = f"{safe_text(agent)}\n{safe_text(command)}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def _is_fresh(rec: dict, now: float, window_hours: float = 24.0) -> bool:
    ts = rec.get("approved_at") or rec.get("at") or ""
    try:
        return (now - _epoch(ts)) <= window_hours * 3600
    except Exception:  # silent: 时间戳或窗口算不成数（比不了大小）就当不新鲜——不放行，照旧走申请  # noqa: BLE001 时间戳或窗口算不成数（比不了大小）就当不新鲜——不放行，照旧走申请
        return False


def reusable_approval(records: dict, fp: str, agent: str, now: float = None,
                      window_hours: float = 24.0):
    """找「同一个人 + 同指纹 + 已批准 + 还没用过 + 24h 内」的最新一条，返回 req_id 或 None。"""
    now = time.time() if now is None else now
    best, best_at = None, -1.0
    for rid, rec in (records or {}).items():
        if rec.get("status") != "approved":
            continue
        if rec.get("fp") != fp or (rec.get("agent") or "") != agent:
            continue
        if rec.get("consumed_at"):
            continue
        if not _is_fresh(rec, now, window_hours):
            continue
        at = _epoch(rec.get("approved_at") or rec.get("at"))
        if at >= best_at:
            best, best_at = rid, at
    return best


def mergeable_pending(records: dict, fp: str, agent: str, rule: str, not_before=None,
                      now: float | None = None, window_hours: float = 24.0):
    """同一个人、同一条规则、同指纹、还挂着没批、24h 内、提在 not_before（当前任务开跑时刻）之后的最新一条申请，
    返回 (申请号, 已合并的笔数) 或 None。给守卫的「同任务同文件申请合并」用（任务 2612181216）：编辑工具的指纹只算
    「人 + 文件路径」，所以同指纹就是同一个文件；「同任务」看申请提出的时刻不早于这张单开跑，登记行的字段不用增。"""
    now = time.time() if now is None else now
    best, best_at = None, -1.0
    for rid, rec in (records or {}).items():
        if rec.get("status") != "pending" or rec.get("fp") != fp:
            continue
        if (rec.get("agent") or "") != agent or (rec.get("rule") or "") != rule:
            continue
        if not _is_fresh(rec, now, window_hours):
            continue
        at = _epoch(rec.get("at"))
        if at <= 0 or (not_before is not None and at < not_before):
            continue
        if at >= best_at:
            count = rec.get("merge_count")
            best, best_at = (rid, count if isinstance(count, int) and count > 1 else 1), at
    return best


def rejected_recent(records: dict, fp: str, agent: str, now: float = None,
                    window_hours: float = 24.0):
    """同指纹最近被拒绝过的申请（24h 内），返回 req_id 或 None。"""
    now = time.time() if now is None else now
    best, best_at = None, -1.0
    for rid, rec in (records or {}).items():
        if rec.get("status") != "rejected":
            continue
        if rec.get("fp") != fp or (rec.get("agent") or "") != agent:
            continue
        if not _is_fresh(rec, now, window_hours):
            continue
        at = _epoch(rec.get("at"))
        if at >= best_at:
            best, best_at = rid, at
    return best

# ---------------- §2A 预授权贯通（任务 2612140185，未决池 #2883）----------------
# LOOP 开工边界批过的授权（LOOP.md §2A 的「预授权:」行）贯通到守卫：规则类与目标都对上、LOOP 在跑、
# 窗口未过 → 自动放行并留痕；任何一处不匹配或解析失败 → 照旧出申请。
# 从严口径：语法按严格键值解析（解析失败=不贯通）；规则 id 必须在规则配置里且不许通配；目标不许单独一个 *、
# 字符集限定；窗口只认绝对时刻；只有 status=running 的 LOOP 算；宵禁（23:00–07:00，B14）里只在两种用户明示之下贯通：
# 登记过的宵禁豁免（任务 2612181172），或 §2A 带「启动前澄清记录」且里面有用户裁定（任务 2612292000）。

PREAUTH_TOKEN = "预授权:"
PREAUTH_KEYS = ("规则", "目标", "主机", "命令", "窗口", "执行者", "动作")
PREAUTH_TARGETS = ("目标", "主机", "命令")          # 目标三选一（任务 2612160853）
PREAUTH_KINDS = {"目标": "path", "主机": "host", "命令": "cmd"}
PREAUTH_HOST_RE = re.compile(r"^[\w.\-]{1,253}$")   # 主机= 只写主机名或 IP：不带用户名、不带通配
PREAUTH_GLOB_RE = re.compile(r"^(?=.*\S)[^|\\`$<>!\n]{1,200}$")   # 命令= 的通配：不许出现竖线（会破表格）、反斜杠、反引号、$ < > !
PREAUTH_HOST_RULES = ("prod_ops", "delete", "kill_session", "git_push", "db_write")   # 主机行盖得住的规则；钱与凭据类永远不在此列
PREAUTH_RULE_RE = re.compile(r"^[a-z][a-z0-9_]*$")
PREAUTH_TARGET_RE = re.compile(r"^[\w./:@\-+*?\[\]\u4e00-\u9fff %]{1,200}$")
PREAUTH_UNTIL_RE = re.compile(r"^至(\d{4}-\d{2}-\d{2}T\d{2}:\d{2})$")
PREAUTH_ACTION_RE = re.compile(r"^[\w\u4e00-\u9fff \-+/]{0,60}$")
PREAUTH_CURFEW_HOURS = frozenset({23, 0, 1, 2, 3, 4, 5, 6})       # B14：23:00–07:00 破坏性远端操作的宵禁
PREAUTH_LOOP_GLOB = "task/*-loop-*/LOOP.md"
# 启动前澄清记录（任务 2612292000；_shared.md §LOOP 启动前澄清第 3 条「预授权=B14 用户明示，夜里照跑」）：
# §2A 同时有预授权行和带用户裁定的「启动前澄清记录」时，宵禁里这一行照样贯通。口径与 nexus/loop_anchor.py 的 CL1 相同：
# 标签行起到 §2A 末尾有「已澄清（来源=…）」一行，或四问表里有答过的行。这里不 import loop_anchor——
# 钩子位部署的是独立副本，带不了 Vault 的 nexus 包。
CLARIFY_LABEL = "启动前澄清记录"
CLARIFY_UNANSWERED = "待澄清"
CLARIFIED_RE = re.compile(r"已澄清\s*[（(]\s*来源\s*[=＝]")
CLARIFY_HINT = ("LOOP.md §2A 的「启动前澄清记录」里要有用户裁定（四问表答过，或一行「已澄清（来源=…）」），"
                "预授权行才在宵禁里贯通（_shared.md §LOOP 启动前澄清）")

# ---------------- 澄清记录来源核验（任务 2612300101；口径同 nexus/loop_anchor.py 的 clarify_source_verdict，任务 2612292033）----------------
# 「已澄清（来源=…）」行与四问表答行里的会话号（2612291541 形态）要到本机事件归档核 LOOP started 前后两小时窗口内有没有
# 该会话的活动痕迹：编造会话号不能免四问，也不能借宵禁例外。守卫是独立副本带不了 nexus 包，三段函数体照抄锚点侧，
# test_2612300101_cl1_guard_sync.py 用同一组 LOOP.md 样本钉住两边一致。
# 与锚点侧唯一的分歧：核不了（LOOP started 拿不到 / 归档不可达）锚点侧 fail-open，守卫按保守不认——宵禁例外只给核得实的来源，
# 拦截提示里写明是哪种「核不了」。没有会话号的记录两边都放（规则允许「已澄清」不带会话号，锚点侧判「无会话标识」）。
CLARIFY_SESSION_RE = re.compile(r"(?<!\d)(26\d{8})(?!\d)")
CLARIFY_VERIFY_WINDOW_SEC = 7200          # 核验窗口：LOOP started 前后两小时
CLARIFY_LOCAL_TZ = timezone(timedelta(hours=8))     # 锚点侧同值：LOOP.md 的 started 按北京时间写


def clarify_archive_dir() -> Path:
    """事件归档目录：环境变量 NEXUS_CLARIFY_ARCHIVE_DIR（测试用）> ~/.nexus/logs/xdr-events-archive（日文件 <YYYY-MM-DD>.jsonl）。"""
    env = os.environ.get("NEXUS_CLARIFY_ARCHIVE_DIR", "").strip()
    return Path(env or "~/.nexus/logs/xdr-events-archive").expanduser()


def _clarify_started_dt(raw) -> datetime | None:
    """LOOP 文件头 started（本地时间，可带时区）→ aware datetime；拿不到返回 None。"""
    raw = str(raw or "").strip()
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=CLARIFY_LOCAL_TZ)


def _archive_window_hit(sess: str, center: datetime, window_sec: int):
    """事件归档里 center±window 内有没有该会话的事件（字段级匹配 session_id / otel_gen_ai_session_id，ts 落在窗内）。
    True=有痕；False=窗口内无痕；None=归档不可达（目录不存在，或覆盖窗口的日文件一个都读不到）。"""
    center_utc = center.astimezone(timezone.utc)
    lo, hi = center_utc.timestamp() - window_sec, center_utc.timestamp() + window_sec
    days = {datetime.fromtimestamp(t, timezone.utc).date() for t in (lo, hi)}
    seen_file = False
    for day in sorted(days):
        try:
            archive = (clarify_archive_dir() / f"{day.isoformat()}.jsonl").open("r", encoding="utf-8", errors="replace")
        except OSError:
            continue
        seen_file = True
        with archive:
            for line in archive:
                if sess not in line:
                    continue
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if sess not in (str(event.get("session_id") or ""),
                                str(event.get("otel_gen_ai_session_id") or "")):
                    continue
                try:
                    ts = datetime.fromisoformat(str(event.get("ts") or "").replace("Z", "+00:00")).timestamp()
                except ValueError:
                    continue
                if lo <= ts <= hi:
                    return True
    return None if not seen_file else False


def _clarify_source_verdict(lines, started_raw) -> tuple:
    """（同锚点侧 clarify_source_verdict）从裁定行里提取会话号，到事件归档核 LOOP started 前后两小时窗口内的活动痕迹。
    返回 (verdict, note)：pass=至少一个会话号查得到窗口内事件；reject=所有会话号窗口内都查不到（编造会话号）；
    unverified=核不了（没有会话标识 / LOOP started 拿不到 / 归档不可达）。"""
    sessions = sorted({s for line in lines for s in CLARIFY_SESSION_RE.findall(str(line))})
    if not sessions:
        return "unverified", "无会话标识"
    started = _clarify_started_dt(started_raw)
    if started is None:
        return "unverified", "LOOP started 拿不到"
    hits = {sess: _archive_window_hit(sess, started, CLARIFY_VERIFY_WINDOW_SEC) for sess in sessions}
    if any(hit is True for hit in hits.values()):
        return "pass", ""
    if all(hit is False for hit in hits.values()):
        return "reject", ("、".join(sessions) + " 在事件归档里没有 LOOP started 前后两小时窗口内的活动痕迹")
    return "unverified", "归档不可达"


def _clarify_trust(a) -> tuple:
    """宵禁例外认不认这条预授权行所在 LOOP 的澄清记录来源：(认, 不认的原因)。
    没有裁定行 → 不认；有会话号且核得实 → 认；没有会话号 → 认（无可核验，同锚点侧）；
    编造会话号（reject）→ 不认；核不了（started 拿不到 / 归档不可达）→ 不认（守卫 fail-closed，原因写进提示）。
    任何异常都当不认——守卫不能因为归档读不了就放行。"""
    try:
        if not a.get("clarified"):
            return False, ""
        verdict, note = _clarify_source_verdict(a.get("clarify_lines") or [], a.get("started"))
        if verdict == "pass" or note == "无会话标识":
            return True, ""
        return False, note or verdict
    except Exception:  # silent: 核验过程出任何错都当不认——宵禁里照旧不贯通，只会更严  # noqa: BLE001 核验过程出任何错都当不认——宵禁里照旧不贯通，只会更严
        return False, "核验出错"


def _preauth_now() -> datetime:
    """预授权判定的「现在」；用例换成替身。"""
    return datetime.now()


def in_curfew(now: datetime = None) -> bool:
    """B14 宵禁：本地时间 23:00–07:00。预授权在宵禁里默认不贯通（硬底线，宁严勿宽）；
    只在两种用户明示之下放行：登记过的宵禁豁免（见下面 curfew_exempt，只管一个 LOOP、只管一次宵禁窗口），
    或 §2A 带用户裁定的「启动前澄清记录」（见 _loop_clarified，任务 2612292000）。"""
    now = _preauth_now() if now is None else now
    return now.hour in PREAUTH_CURFEW_HOURS


# ---------------- 宵禁豁免（任务 2612181172，用户 2026-12-19 14:2x 裁定「只加豁免口子」，未决池 #3058②）----------------
# 豁免是「用户明示、只管一个 LOOP、只管一次宵禁窗口」的口子：登记时写下谁何时说的（备注至少 BATCH_NOTE_MIN 个字），
# 窗口一过自动失效，不跨夜、不续期。它只放行这个 LOOP 的预授权行在宵禁里的贯通；
# 规则、执行者、目标、授权窗口、「最近被用户拒过」这些判定一样不少。
EXEMPT_LOOP_ID_RE = re.compile(r"^[\w\-]{1,40}$")
EXEMPT_HINT = ("用户明示豁免这一次的话：`sensitive-ops.sh preauth exempt <LOOP编号> --note \"<用户原话+时间>\"`"
               "（只管这一个 LOOP、只管这一次宵禁窗口）")


def exempt_path() -> Path:
    """豁免记录文件：环境变量 NEXUS_SENSITIVE_EXEMPT_FILE（测试用）> ~/.nexus/xdr/sensitive-preauth-exemptions.json。"""
    env = os.environ.get("NEXUS_SENSITIVE_EXEMPT_FILE", "").strip()
    return Path(env or "~/.nexus/xdr/sensitive-preauth-exemptions.json").expanduser()


def load_exemptions() -> list:
    """读豁免记录。文件不存在或坏了返回空列表——按「没有豁免」处理，不会变成放行。"""
    try:
        data = json.loads(exempt_path().read_text(encoding="utf-8"))
        return data.get("entries", []) if isinstance(data, dict) else []
    except Exception:  # silent: 豁免文件读不了或写坏了就当「没有豁免」——只会更严，不会变成放行  # noqa: BLE001 豁免文件读不了或写坏了就当「没有豁免」——只会更严，不会变成放行
        return []


def _save_exemptions(entries) -> None:
    p = exempt_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(safe_text(json.dumps({"entries": entries}, ensure_ascii=False, indent=1)), encoding="utf-8")
    os.replace(tmp, p)


def curfew_window(now: datetime) -> tuple:
    """这一次宵禁窗口的 (起点, 终点)。现在在宵禁里（23:00 之后到次日 07:00）就是当前这一窗；
    白天登记的就是接下来的那一窗（今晚 23:00 到明早 07:00）。"""
    begin = now.replace(hour=23, minute=0, second=0, microsecond=0)
    if now < begin and now.hour in PREAUTH_CURFEW_HOURS:      # 00:00–07:00：这一窗从昨天 23:00 开始
        begin -= timedelta(days=1)
    return begin, begin + timedelta(hours=8)


def curfew_exempt(loop_id, now: datetime, entries=None) -> dict:
    """这个 LOOP 在此刻的宵禁窗口里有没有生效的豁免：有就返回那一条，没有返回空字典。
    窗口按起止时刻对上才算——上一次窗口登记的豁免到了下一次窗口自然对不上，这就是「窗口结束自动失效」。"""
    try:
        begin, end = curfew_window(now)
    except Exception:  # silent: 时刻算不出窗口就当没有豁免——只会更严，不会变成放行  # noqa: BLE001 时刻算不出窗口就当没有豁免——只会更严，不会变成放行
        return {}
    for e in (entries if entries is not None else load_exemptions()):
        if (isinstance(e, dict) and not e.get("revoked") and str(e.get("loop_id") or "") == str(loop_id or "")
                and _epoch(e.get("window_start")) == begin.timestamp() and _epoch(e.get("window_end")) == end.timestamp()):
            return e
    return {}


def _curfew_passes(a, now: datetime, entries) -> str:
    """宵禁里这一行预授权放不放：放行返回依据——"exempt"（这个 LOOP 登记了本次窗口的宵禁豁免）或
    "clarified"（§2A 有带用户裁定的「启动前澄清记录」且来源核得实，_shared.md §LOOP 启动前澄清第 3 条：预授权=B14 用户明示）；
    不放行返回空串。白天的调用方不问这里——归档核验（_clarify_trust）也只在宵禁分支里做。"""
    if curfew_exempt(a.get("loop_id"), now, entries):
        return "exempt"
    if _clarify_trust(a)[0]:
        return "clarified"
    return ""


def _night_refusal(a, where: str) -> str:
    """宵禁里这一行不放行时的说明：有裁定行但来源核不实／核不了 → 写明原因（任务 2612300101：归档不可达也按保守不认，在这里标注）；
    没有裁定行 → 原来说法。"""
    if a.get("clarified"):
        note = _clarify_trust(a)[1]
        return (f"{where} 在宵禁里，启动前澄清记录的来源未通过核验（{note}），按保守不贯通；也没有登记宵禁豁免")
    return f"{where} 在宵禁里，这个 LOOP 没有带用户裁定的「启动前澄清记录」，也没有登记宵禁豁免"


def preauth_exempt(loop_id, note, ident=None, now=None) -> tuple:
    """登记一次宵禁豁免，返回 (记录, None)；校验不过返回 (None, 说明)，这时不写任何东西。

    登记的人：用户本人，或主控名单里的执行者（替用户记下明示，主控名单与批次代声明是同一个）；
    别的执行者不能给自己开豁免。"""
    loop_id = str(loop_id or "").strip()
    if not EXEMPT_LOOP_ID_RE.match(loop_id):
        return None, "LOOP 编号不对：只能用字母、数字、下划线、连字符，1 到 40 个字符"
    note = _note_text(note)
    if not batch_note_ok(note):
        return None, (f"备注必填、至少 {BATCH_NOTE_MIN} 个字，要写明谁何时明示的（用户原话+时间）；"
                      f"现在 {len(note)} 字")
    ident = _approver_identity() if ident is None else ident
    who = ""
    if ident["kind"] == "unknown":
        return None, f"调用方判不出是真人还是执行者（{ident['basis']}）：拿不准按认不出处理，没有登记"
    if ident["kind"] == "executor":
        if not ident["name"]:
            return None, f"调用方是执行者会话但认不出名字（{ident['basis']}）：没有登记"
        if ident["name"] not in BATCH_DECLARERS:
            return None, (f"执行者 {ident['name']} 不在主控名单里：宵禁豁免只由用户本人或主控（替用户记下明示）登记，"
                          f"没有登记")
        who = ident["name"]
    now = _preauth_now() if now is None else now
    begin, end = curfew_window(now)
    rec = {"id": "EXM-" + secrets.token_hex(4), "loop_id": loop_id, "note": note,
           "window_start": begin.isoformat(timespec="seconds"), "window_end": end.isoformat(timespec="seconds"),
           "created_at": now_iso(), "created_by": who or ident.get("user") or "",
           "created_by_kind": "executor" if who else "human", "basis": str(ident.get("basis") or "")[:200]}
    entries = load_exemptions()
    entries.append(rec)
    _save_exemptions(entries)
    return rec, None


def _cli_preauth_exempt(args) -> int:
    """preauth exempt <LOOP编号> --note "<用户明示原文+时间>"：登记一次宵禁豁免。

    只管这一个 LOOP、只管这一次宵禁窗口（窗口起止写进记录，过了就自动失效）。做成之后往申请台账追加一行审计。
    """
    if not args:
        return _usage()
    loop_id, note = args[0], safe_text(_flag_value(args, "--note"))
    ident = _approver_identity()
    rec, err = preauth_exempt(loop_id, note, ident=ident)
    if err:
        _audit_approve("preauth_exempt_denied", f"LOOP {str(loop_id).strip()}", "", ident, reason=err)
        print(f"没有登记：{err}")
        return 3
    _audit_approve("preauth_exempt", f"LOOP {rec['loop_id']}", "", ident, reason=note)
    print(safe_text(json.dumps(rec, ensure_ascii=False)))
    print(f"宵禁豁免已登记：LOOP {rec['loop_id']} 的预授权行在 {rec['window_start'][:16].replace('T', ' ')} 到 "
          f"{rec['window_end'][:16].replace('T', ' ')} 这一窗里贯通，窗口一过自动失效", file=sys.stderr)
    return 0


def _no(why, reason: str):
    """预授权行认不了：把原因记进 why（给了列表才记），返回 None。"""
    if isinstance(why, list):
        why.append(reason)
    return None


def parse_preauth(text, cfg=None, now: datetime = None, why: list = None):
    """从一行文本里解析「预授权: 规则=<id,…> <目标三选一> 窗口=至<YYYY-MM-DDTHH:MM> [执行者=<名,…>] [动作=<…>]」。

    目标三选一（任务 2612160853）：目标=<路径通配或命令字面>（老写法：有路径按 glob，只有命令按字面子串）；
    主机=<ip或域名,…>（命令实际连到这些主机就算，不看用户名与参数写法）；命令=<通配>（整条命令按通配比）。
    返回 {rules, target, key, kind, hosts, until, executors, action, raw}；任何一处不合格返回 None——没写全、键重复、
    规则 id 不在配置里或带通配、目标不是三选一 / 为空 / 单独一个 * / 带非法字符 / 主机带用户名、窗口不是绝对时刻
    或已过、执行者名不合样式。具体是哪一处写进 why（给了列表才记）：拦截提示与 preauth lint / test 靠它说原因。
    只按文本解析，不执行其中任何内容；表格行里「预授权:」之后到第一条竖线为止是要解析的正文。
    """
    m = re.search(re.escape(PREAUTH_TOKEN) + r"\s*(.*)", str(text or ""))
    if not m:
        return _no(why, "这一行里没有「预授权:」")
    body = re.split(r"\|", m.group(1))[0].strip()
    if not body:
        return _no(why, "「预授权:」后面是空的")
    kv = {}
    for part in re.split(r"\s+(?=%s=)" % "|".join(PREAUTH_KEYS), body):
        key, sep, value = part.partition("=")
        if not sep:
            return _no(why, f"「{part}」不是 键=值 的写法")
        if key not in PREAUTH_KEYS:
            return _no(why, f"不认识键「{key}」（只认 {' / '.join(PREAUTH_KEYS)}）")
        if key in kv:
            return _no(why, f"键「{key}」写了两遍")
        kv[key] = value.strip()
    # 键名打错（备注= / 说明= …）不会被上面的切分切开，会粘在上一项的值后面；值的里面再出现「中文词=」就是这种情况
    stray = next((m.group(1) for v in kv.values() for m in [re.search(r"(?:^|\s)([\u4e00-\u9fff]+)=", v)] if m), "")
    if stray:
        return _no(why, f"不认识键「{stray}」（只认 {' / '.join(PREAUTH_KEYS)}）")
    kind_key = next((k for k in PREAUTH_TARGETS if k in kv), "")
    if sum(1 for k in PREAUTH_TARGETS if k in kv) > 1:
        return _no(why, "目标只能写一个（" + " / ".join(PREAUTH_TARGETS) + " 三选一），这一行写了 "
                   + "、".join(k for k in PREAUTH_TARGETS if k in kv))
    missing = [k for k in ("规则", "窗口") if k not in kv] + ([] if kind_key else ["目标（三选一）"])
    if missing:
        cut = "（这一行里有竖线：竖线之后算表格的下一格，不算这一行——键值里不要写 |）" if "|" in m.group(1) else ""
        return _no(why, "没写全，缺：" + "、".join(missing) + cut)
    rules = [r.strip() for r in kv["规则"].split(",")]
    bad = [r for r in rules if not PREAUTH_RULE_RE.match(r)]
    if bad:
        return _no(why, "规则 id 只能是小写字母开头、由小写字母数字下划线组成，不许通配：" + "、".join(bad))
    cfg = cfg if cfg is not None else load_config()
    known = {str(rule.get("id")) for rule in (cfg.get("rules") or [])}
    unknown = [r for r in rules if r not in known]
    if unknown:
        return _no(why, "规则 id 不在 sensitive-ops.yaml 里：" + "、".join(unknown))
    target, hosts = kv[kind_key], []
    if kind_key == "目标":
        if target == "*" or not PREAUTH_TARGET_RE.match(target):
            return _no(why, "目标= 不能是单独一个 *，字符只认路径、通配和中英文：" + (target or "（空）"))
    elif kind_key == "主机":
        hosts = [h.strip() for h in target.split(",")]
        if not all(PREAUTH_HOST_RE.match(h) for h in hosts):
            return _no(why, "主机= 每一项只能是 IP 或域名（不带用户名、端口、路径），逗号分隔：" + (target or "（空）"))
    elif not PREAUTH_GLOB_RE.match(target):
        return _no(why, "命令= 不能为空、不能超过 200 字，不能带竖线和 shell 符号（| \\ ` $ < > !）：" + target[:80])
    mu = PREAUTH_UNTIL_RE.match(kv["窗口"])
    if not mu:
        return _no(why, "窗口要写成绝对时刻 窗口=至YYYY-MM-DDTHH:MM，精确到分钟：" + (kv["窗口"] or "（空）"))
    try:
        until = datetime.strptime(mu.group(1), "%Y-%m-%dT%H:%M")
    except ValueError:
        return _no(why, "窗口的时刻不是真实时间（月份 / 日期 / 时超出范围）：" + mu.group(1))
    now = _preauth_now() if now is None else now
    if until <= now:
        return _no(why, f"窗口已过（至 {until:%Y-%m-%d %H:%M}，现在 {now:%Y-%m-%d %H:%M}）")
    executors = None
    if kv.get("执行者"):
        executors = [e.strip() for e in kv["执行者"].split(",")]
        if not all(PREAUTH_RULE_RE.match(e) for e in executors):
            return _no(why, "执行者名只能是小写字母、数字、下划线：" + kv["执行者"])
    action = kv.get("动作", "")
    if not PREAUTH_ACTION_RE.match(action):
        return _no(why, "动作字段不要带括号等符号，最多 60 个字（说明文字挪到备注格）：" + action[:40])
    return {"rules": rules, "target": target, "key": kind_key, "kind": PREAUTH_KINDS[kind_key], "hosts": hosts,
            "until": until, "executors": executors, "action": action, "raw": body}


def _loop_frontmatter(text: str) -> dict:
    """LOOP.md 文件头的键值（只认顶层 key: value，值去掉成对引号）；与 loop_anchor 读 status 的字段同口径。"""
    m = re.match(r"^---\n(.*?)\n---", text, re.S)
    if not m:
        return {}
    out = {}
    for line in m.group(1).splitlines():
        key, sep, value = line.partition(":")
        if sep and not key.startswith((" ", "\t")):
            out[key.strip()] = value.strip().strip('"').strip("'")
    return out


def _section_2a_lines(text: str) -> list:
    """§2A 节内的行：从「## 2A」标题到下一个标题为止，带文件行号（1 起）。HTML 注释块（<!-- … -->）不算——
    模板里写语法说明的那段注释本身就含「预授权:」记号，它是文档不是授权。"""
    out, inside, in_comment = [], False, False
    for no, line in enumerate(text.splitlines(), 1):
        if re.match(r"^##\s", line):
            inside, in_comment = bool(re.match(r"^##\s*2A\b", line)), False
            continue
        if not inside:
            continue
        if in_comment:
            if "-->" in line:
                in_comment = False
            continue
        if "<!--" in line:
            in_comment = "-->" not in line
            continue
        out.append((no, line))
    return out


_SEP_ROW_RE = re.compile(r"^\|(\s*:?-{1,}:?\s*\|)+$")


def _table_data_rows(lines: list) -> list:
    """几行文字里表格的数据行（跳过表头与分隔线）：[单元格列表]。表格被非表格行打断之后再出现的表
    要重新找自己的表头——与 nexus/loop_anchor.py 的 table_data_rows 同口径。"""
    rows, after_header = [], False
    for line in lines:
        text = line.strip()
        cells = None
        if len(text) >= 2 and text.startswith("|") and text.endswith("|"):
            cells = [c.strip() for c in text[1:-1].split("|")]
        if cells is None:
            after_header = False
            continue
        if _SEP_ROW_RE.match(text):
            after_header = True
            continue
        if after_header:
            rows.append(cells)
    return rows


def _clarify_ruling_lines(text: str):
    """§2A「启动前澄清记录」里的裁定行：「已澄清（来源=…）」行，加四问表里答过的行（第 3 格起非空且不以「待澄清」开头）的整行文字。
    小节从带标签的那一行起到 §2A 末尾；注释块里的引导不算（_section_2a_lines 已剥掉）。没有这一小节返回 None。
    裁定行原文字给来源核验用（任务 2612300101：里面的会话号要到事件归档核）。"""
    lines = [line for _, line in _section_2a_lines(text)]
    start = next((i for i, line in enumerate(lines) if CLARIFY_LABEL in line), None)
    if start is None:
        return None
    block = lines[start:]
    clarified = [line for line in block if CLARIFIED_RE.search(line)]
    answered = ["| " + " | ".join(cells) + " |" for cells in _table_data_rows(block)
                if any(cell and not cell.startswith(CLARIFY_UNANSWERED) for cell in cells[2:])]
    return clarified + answered


def _loop_clarified(text: str) -> bool:
    """这份 LOOP.md 的 §2A 有没有带用户裁定的「启动前澄清记录」（口径同 nexus/loop_anchor.py 的 CL1）：
    有「已澄清（来源=…）」一行，或四问表里有答过的行。只看有没有裁定行；来源核不核得实由 _clarify_trust 在宵禁分支里判。
    注释块里的引导不算。判不了、读不了都当没有——只会更严，不会变成放行。"""
    try:
        return bool(_clarify_ruling_lines(text))
    except Exception:  # silent: 澄清记录判不了就当没有——宵禁里照旧不贯通，只会更严  # noqa: BLE001 澄清记录判不了就当没有——宵禁里照旧不贯通，只会更严
        return False


def load_running_loop_auths(vault=None) -> list:
    """在跑 LOOP（文件头 status=running）的 §2A 里含「预授权:」的行：
    [{loop_id, file, line_no, text, clarified, clarify_lines, started}]，按文件路径顺序；clarified = 这份 LOOP 有带用户裁定的
    「启动前澄清记录」（宵禁里预授权行贯通的依据之一，见 _curfew_passes）；clarify_lines / started 是它的裁定行原文与
    LOOP started（来源核验用，任务 2612300101）。读不了、找不到都当没有（不贯通）。"""
    try:
        root = Path(vault) if vault else vault_root()
        if not root or not Path(root).is_dir():
            return []
        out = []
        for p in sorted(Path(root).glob(PREAUTH_LOOP_GLOB)):
            try:
                text = p.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            fm = _loop_frontmatter(text)
            if fm.get("status") != "running":
                continue
            ruling = _clarify_ruling_lines(text) or []
            for no, line in _section_2a_lines(text):
                if PREAUTH_TOKEN in line:
                    out.append({"loop_id": fm.get("loop_id") or p.parent.name.split("-")[0],
                                "file": str(p.relative_to(root)), "line_no": no, "text": line,
                                "clarified": bool(ruling), "clarify_lines": ruling, "started": fm.get("started") or ""})
        return out
    except Exception:  # silent: 根目录取不到、遍历不出、某一份 LOOP.md 解析时抛错，都当没有预授权行——不贯通，照旧逐条问  # noqa: BLE001 根目录取不到、遍历不出、某一份 LOOP.md 解析时抛错，都当没有预授权行——不贯通，照旧逐条问
        return []


def _target_matches_path(target: str, path: str) -> bool:
    """路径目标：对入参的几种写法做 glob；目标写成相对路径时再按层级比两次——尾部同样多的层级比一次，
    Vault 根里的绝对路径（钩子传来的 file_path 都是绝对路径）从任意一层起到末尾整体再比一次。
    为什么加第二次（任务 2612300128）：目标末层是 ** 时尾部按层对齐会错位——「05-System/自动化脚本/pypi/nexusos-xdr/**」
    对「…/pypi/nexusos-xdr/src/nexusos_xdr/x.py」截尾部五层得到「pypi/nexusos-xdr/src/nexusos_xdr/x.py」，永远对不上；
    于是 preauth test（相对写法）放行、Edit 钩子（绝对写法）照拦，新建文件也一样。只对 Vault 根内的路径这么做：
    相对写法的目标说的是 Vault 里的位置，Vault 外同名的目录树不算。"""
    tparts = [x for x in target.split("/") if x]
    root = str(vault_root()).rstrip("/")
    for form in _path_forms(path):
        if fnmatch.fnmatchcase(form, target):
            return True
        comp = form.replace("\\", "/").split("/")
        if len(comp) >= len(tparts) and fnmatch.fnmatchcase("/".join(comp[-len(tparts):]), target):
            return True
        if not target.startswith("/") and (not form.startswith("/") or (root and form.startswith(root + "/"))):
            for i in range(1, len(comp)):
                if fnmatch.fnmatchcase("/".join(comp[i:]), target):
                    return True
    return False


def _say(explain, text: str) -> None:
    if explain is not None:
        explain.append(text)


def _asking_rules(command: str, cfg: dict) -> set:
    """这条命令碰到的所有「要问」的规则（ask / deny）。守卫平时只报最严的那一条；主机行盖不盖得住，
    得看每一条被碰到的规则——不然排在后面的钱与凭据类会借前面的规则溜过去。"""
    hitting = set()
    for rule in (cfg or {}).get("rules") or []:
        hit_rid, hit_action, _note = classify_ex(command=command, cfg={"rules": [rule]})
        if hit_rid and hit_action in ("ask", "deny"):
            hitting.add(hit_rid)
    return hitting


def _host_covers(auth_hosts, command: str, cfg: dict) -> tuple:
    """「主机=」的行盖不盖得住这一条命令：(盖得住, 盖不住的原因)。口径（任务 2612160853）：
    命令切成一段一段，连远端的 ssh / scp / rsync 那几段，每一段连的主机都得在授权名单里；
    其余（本机）那几段什么要问的规则都不能碰——主机行只盖远端那一段，本机的照旧问。"""
    parts = split_remote(command)
    remote = [p for p in parts if p["remote"]]
    if not remote:
        return False, "命令里没有连远端的 ssh / scp / rsync（主机行只盖真正连到主机的命令）"
    outside = sorted({h for p in remote for h in p["hosts"] if h not in auth_hosts})
    if outside:
        return False, f"连的主机里有没授权的（{'、'.join(outside)}）；这一行授权的是 {'、'.join(auth_hosts)}"
    local = "\n".join(p["text"] for p in parts if not p["remote"]).strip()
    if local:
        hit_rid, hit_action, _note = classify_ex(command=local, cfg=cfg)
        if hit_rid is not None and hit_action != "log":
            return False, f"除了连远端的那几段，本机这段还命中规则 {hit_rid}：主机行只盖远端那一段，本机的照旧问"
    return True, ""


def _preauth_never_paths(cfg) -> list:
    """预授权盖不住的路径通配：与批次永不放行清单同一份（任务 2612300128——路径匹配修好以后，LOOP 的 ** 目标会盖到守卫自己的文件）。
    清单取不到就按「什么都盖不住」——只会更严。"""
    try:
        return batch_never_paths(cfg)
    except Exception:  # silent: 清单取不到时若按空清单算就放宽了闸，这里反过来按全盖不住算  # noqa: BLE001
        return ["**"]


def _preauth_never_hit(path: str, cfg) -> bool:
    return _write_target_hit(_preauth_never_paths(cfg), path)


def _preauth_covers(p: dict, rid: str, path: str, command: str, cfg: dict) -> tuple:
    """一条解析过的预授权行盖不盖得住这一条申请：(盖得住, 盖不住的原因)。"""
    kind = p.get("kind", "path")
    if path and _preauth_never_hit(path, cfg):
        return False, "守卫自己的文件、规则配置、用户目录与带凭据字样的文件不走预授权（与批次同一份永不放行清单），照旧逐条申请"
    if path:
        if kind != "path":
            return False, f"这一行写的是「{p.get('key', '')}=」，盖不住写文件的请求（写文件要用 目标=<路径通配>）"
        if not _target_matches_path(p["target"], path):
            return False, f"目标通配「{p['target']}」没盖住这个路径"
        return True, ""
    if not command:
        return False, "既没有命令也没有路径"
    if kind == "cmd":
        if fnmatch.fnmatchcase(command, p["target"]):
            return True, ""
        return False, f"命令与通配「{p['target']}」对不上"
    if kind == "host":
        hitting = _asking_rules(command, cfg)
        forbidden = sorted(hitting - set(PREAUTH_HOST_RULES))
        if forbidden:
            return False, f"主机行盖不住规则 {'、'.join(forbidden)}（钱与凭据类只能逐条批，或写 命令=<通配>）"
        missing = sorted(hitting - set(p["rules"]))
        if missing:
            return False, f"这一行没有列规则 {'、'.join(missing)}（主机行只盖列了的规则）"
        return _host_covers(p["hosts"], command, cfg)
    if any(ch in p["target"] for ch in "*?["):
        return False, "只有命令的请求，目标= 必须是字面（不带通配）；部署 / 上传请写 主机=<ip>，按形状认请写 命令=<通配>"
    if p["target"] in command:
        return True, ""
    return False, f"命令里没有「{p['target']}」这几个字（目标= 对命令只按字面比；部署 / 上传请写 主机=<ip>）"


def preauth_matches(rid, path=None, command=None, agent="", cfg=None, now=None, auths=None, explain=None) -> list:
    """这一条申请能不能按 §2A 预授权放行：返回命中的 [{loop_id, file, line_no, parsed, curfew_basis}]，空列表=不放行。
    顺序：宵禁（登记的豁免 / 带用户裁定的启动前澄清记录，二其一）→ 逐行解析（规则 id、窗口、语法）→ 规则类 →
    执行者 → 目标（三种写法，见 _preauth_covers）。curfew_basis 是宵禁里放行的依据（exempt / clarified），白天为空串。
    explain 是个列表时，往里写「哪一行、为什么没盖住」（拦截提示与 preauth test 用）；没有在跑的预授权行时不写。
    任何异常都当不放行（守卫不能因为一张 LOOP 文件读不了就放行）。"""
    try:
        if not rid:
            return []
        cfg = cfg if cfg is not None else load_config()
        auths = load_running_loop_auths() if auths is None else auths
        if not auths:
            return []
        night = in_curfew(now)
        now = _preauth_now() if now is None else now      # 守卫入口不传「现在」：豁免窗口要按这同一个时刻算
        entries = load_exemptions() if night else []
        if night and not any(_curfew_passes(a, now, entries) for a in auths):
            # 宵禁里一行都放不了：没有登记豁免、也没有核得实的启动前澄清记录——照旧一律不贯通，提示里带上两条通道；
            # 有裁定行却没放行的，写明是来源核不实（编造会话号）还是核不了（任务 2612300101）
            untrusted = next((a for a in auths if a.get("clarified")), None)
            if untrusted is not None:
                _say(explain, "现在在宵禁（23:00–07:00，B14），预授权一律不贯通：启动前澄清记录的来源未通过核验（"
                              + _clarify_trust(untrusted)[1] + "），按保守不认；" + CLARIFY_HINT + "；或 " + EXEMPT_HINT)
            else:
                _say(explain, "现在在宵禁（23:00–07:00，B14），预授权一律不贯通：这些行所在的 LOOP 既没有带用户裁定的"
                              "「启动前澄清记录」，也没有登记宵禁豁免；" + CLARIFY_HINT + "；或 " + EXEMPT_HINT)
            return []
        hits = []
        for a in auths:
            where = f"LOOP {a.get('loop_id')} 行 {a.get('line_no')}"
            basis = _curfew_passes(a, now, entries) if night else ""
            if night and not basis:
                _say(explain, _night_refusal(a, where))
                continue
            why = []
            p = parse_preauth(a.get("text", ""), cfg=cfg, now=now, why=why)
            if not p:
                _say(explain, f"{where} 守卫认不了：{why[0] if why else '语法不合'}")
                continue
            if rid not in p["rules"]:
                _say(explain, f"{where} 没有列规则 {rid}")
                continue
            if p["executors"] is not None and agent not in p["executors"]:
                _say(explain, f"{where} 执行者只限 {'、'.join(p['executors'])}，不含 {agent or '（认不出）'}")
                continue
            ok, why = _preauth_covers(p, rid, path, command, cfg)
            if not ok:
                _say(explain, f"{where}：{why}")
                continue
            hits.append({"loop_id": a.get("loop_id"), "file": a.get("file"), "line_no": a.get("line_no"),
                         "parsed": p, "curfew_basis": basis})
        return hits
    except Exception:  # silent: 任何异常都当不放行——守卫不能因为一张 LOOP 文件读不了、一行预授权解析不了就放行  # noqa: BLE001 任何异常都当不放行——守卫不能因为一张 LOOP 文件读不了、一行预授权解析不了就放行
        return []


def new_req_id() -> str:
    return "REQ-" + secrets.token_hex(4)


def now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _epoch(ts) -> float:
    try:
        return datetime.fromisoformat(str(ts)).timestamp()
    except Exception:  # silent: 时间戳解析不了按 0 处理——用到它的地方都是「到没到期、新不新鲜」，一律判成过期、不新鲜  # noqa: BLE001 时间戳解析不了按 0 处理——用到它的地方都是「到没到期、新不新鲜」，一律判成过期、不新鲜
        return 0.0


# ---------------- 批量授权名单 ----------------

def allow_path(cfg=None) -> Path:
    env = os.environ.get("NEXUS_SENSITIVE_ALLOW_FILE", "").strip()
    cfg = cfg if cfg is not None else load_config()
    return Path(env or cfg.get("allow_file") or "~/.nexus/xdr/sensitive-ops-allow.json").expanduser()


def load_allow(cfg=None) -> list:
    try:
        data = json.loads(allow_path(cfg).read_text(encoding="utf-8"))
        return data.get("entries", []) if isinstance(data, dict) else []
    except Exception:  # silent: 授权名单读不了或写坏了就当空名单——只是不再按名单直接放行，规则照旧逐条判  # noqa: BLE001 授权名单读不了或写坏了就当空名单——只是不再按名单直接放行，规则照旧逐条判
        return []


def _save_allow(entries, cfg=None) -> None:
    p = allow_path(cfg)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(safe_text(json.dumps({"entries": entries}, ensure_ascii=False, indent=1)), encoding="utf-8")


def allow_hit(text, entries=None, cfg=None):
    """命中未过期、未撤销的授权条目则返回该条目，否则 None。"""
    for e in (entries if entries is not None else load_allow(cfg)):
        if e.get("revoked"):
            continue
        if e.get("expires_at") and _epoch(e["expires_at"]) <= time.time():
            continue
        if e.get("pattern") and fnmatch.fnmatchcase(str(text), str(e["pattern"])):
            return e
    return None


# ---------------- 明文口令：不进台账、不出口（任务 2612181169） ----------------
# 用户 2026-12-19 14:15 裁定「暂不轮换口令，做守卫脱敏防再犯」。
# 口令写进命令全文，而命令全文会原样进申请台账、事件、邮件与会话管道日志。这里认两种形态：
#   ① `sshpass -p <口令>`；② `SSHPASS=<口令>`（直接赋给 sshpass 读的那个变量，再配 sshpass -e 用，
#      口令照样进了命令全文——存量台账里按值核对出来的 11 处都是这一种）。
# 口令带单引号、双引号或不带引号，值里没有空白；跟着变量引用（"$PASS"、$PASS）的不算。
# 正路是口令不进命令——凭据档案里取出来放进环境变量，再用 sshpass -e（MEM#147722）。
# 占位是固定的一串星号，不留首尾字符（MEM#122094：模式可见、值不可见）。
_PLAINTEXT_PASS_VALUE = r"""(?:'(?!\$)([^'\s]*)'|"(?!\$)([^"\s]*)"|([^\s'";|&$][^\s'";|&]*))"""
PLAINTEXT_PASS_RE = re.compile(
    r"(sshpass\s+-p\s*|(?<![A-Za-z0-9_])SSHPASS\s*=\s*)" + _PLAINTEXT_PASS_VALUE)
PLAINTEXT_PASS_PLACEHOLDER = "***"
PLAINTEXT_PASS_RULE = "sshpass_plaintext"
PLAINTEXT_PASS_WHY = (
    "命令里带着明文口令（直接写在 sshpass 的 -p 后面，或直接赋给 SSHPASS 变量），"
    "不生成申请、口令不落台账。"
    "正路是口令不进命令：从凭据档案取出来放进环境变量，再用 sshpass -e——"
    'PASS="$(python3 <读档脚本> <凭据档案>)"，然后 SSHPASS="$PASS" sshpass -e ssh …（MEM#147722）')


def plaintext_pass_hits(text) -> list:
    """命令全文里明文口令的值，按出现的顺序；没有就是空表。只给判定与打码用，不要打印出来。

    打过码的文本（口令的位置已是占位）不算——否则同一句话会被再次当成明文。
    """
    if not isinstance(text, str) or ("sshpass" not in text and "SSHPASS" not in text):
        return []
    return [v for v in (next((g for g in m.groups()[1:] if g is not None), "")
                       for m in PLAINTEXT_PASS_RE.finditer(text))
            if v and v != PLAINTEXT_PASS_PLACEHOLDER]


def mask_plaintext(text):
    """把明文口令的值整体换成占位；不是文本、或没有这种形态就原样返回。"""
    if not isinstance(text, str) or ("sshpass" not in text and "SSHPASS" not in text):
        return text
    return PLAINTEXT_PASS_RE.sub(lambda m: m.group(1) + PLAINTEXT_PASS_PLACEHOLDER, text)


# ---------------- 申请记录（JSONL，只追加；读时按 req_id 折叠成最后状态） ----------------

def requests_path(cfg=None) -> Path:
    env = os.environ.get("NEXUS_SENSITIVE_REQUESTS_FILE", "").strip()
    cfg = cfg if cfg is not None else load_config()
    return Path(env or cfg.get("requests_file") or "~/.nexus/xdr/sensitive-requests.jsonl").expanduser()


def append_request(rec: dict, cfg=None, path=None) -> None:
    p = Path(path).expanduser() if path else requests_path(cfg)
    p.parent.mkdir(parents=True, exist_ok=True)
    # 2612181169：口令不落台账——每个文本字段里的明文口令换成占位再写。指纹字段是十六进制，不受影响。
    rec = {k: (mask_plaintext(v) if isinstance(v, str) else v) for k, v in rec.items()}
    line = safe_text(json.dumps(rec, ensure_ascii=False))
    with p.open("a", encoding="utf-8") as f:
        f.write(line + "\n")


def load_requests(cfg=None, path=None) -> dict:
    """按 req_id 折叠：后写的状态覆盖先写的（批准/拒绝就是追加一条同编号的新状态）。"""
    p = Path(path).expanduser() if path else requests_path(cfg)
    folded = {}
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
        if isinstance(rec, dict) and rec.get("req_id"):
            folded[rec["req_id"]] = {**folded.get(rec["req_id"], {}), **rec}
    return folded


def set_status(req_id: str, status: str, note: str = "", actor: str = "") -> bool:
    records = load_requests()
    if req_id not in records:
        return False
    append_request({"req_id": req_id, "status": status, "at": now_iso(),
                    "actor": actor or os.environ.get("USER", "user"), "note": note})
    return True


# ---------------- 认领：待批申请先到先得（任务 2612281021 第②点，用户 2026-12-28 裁定 MEM#152032） ----------------
# 为什么要认领：批复权跟授权链走之后，链内主控可能离线；别的主控经 init 清单看到「原主控离线」的单可以代管，
# 两个主控同时代管同一条时只能有一个算数。台账是追加写的，两个进程同时「读到没主→各追加一行」会双成功——
# 所以读-判-写三步放在台账旁的锁文件里（flock），后到的在锁里读到先到的 claimed_by 就失败（2612251443 同族教训：纯 RCW 不够）。

def claim_request(req_id: str, agent: str, path=None, now: float = None) -> tuple:
    """认领一条 pending 申请：台账追加 claimed_by / claimed_at。返回 (ok, 说明)。
    只认 pending 且没人认领（已被自己认领=幂等成功）；已批准 / 作废 / 已被别人认领 → 失败，什么都不写。"""
    try:
        import fcntl
    except ImportError:   # pragma: no cover — 没有 flock 的平台退化为无锁
        fcntl = None
    p = Path(path).expanduser() if path else requests_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    lock_path = p.with_name(p.name + ".claim.lock")
    now = time.time() if now is None else float(now)
    try:
        f = lock_path.open("a")
    except Exception as e:  # noqa: BLE001 — 锁文件开不了就不认领（宁可没人代管，不可双认领）
        return False, f"锁文件开不了: {type(e).__name__}"
    try:
        if fcntl is not None:
            fcntl.flock(f.fileno(), fcntl.LOCK_EX)
        rec = load_requests(path=str(p)).get(req_id)
        if not rec:
            return False, "不存在"
        if rec.get("status") != "pending":
            return False, f"状态是 {rec.get('status')}，不是 pending"
        owner = str(rec.get("claimed_by") or "")
        if owner and owner != agent:
            return False, f"已被 {owner} 认领"
        if owner == agent:
            return True, "已是自己认领"
        append_request({"req_id": req_id, "claimed_by": agent, "claimed_at": now, "at": now_iso()}, path=str(p))
        back = load_requests(path=str(p)).get(req_id) or {}
        if str(back.get("claimed_by") or "") != agent:   # 写后复核：锁内本不该发生，发生了以盘上为准
            return False, f"写后复核发现被 {back.get('claimed_by')} 抢先"
        return True, "claimed"
    finally:
        if fcntl is not None:
            try:
                fcntl.flock(f.fileno(), fcntl.LOCK_UN)
            except Exception:  # noqa: BLE001
                pass
        f.close()


def _cli_claim(rest) -> int:
    """claim REQ [--agent 名]：认领一条待批申请。没给 --agent 就按批人身份链认（与 approve 同一条链）。"""
    if not rest or rest[0].startswith("-"):
        return _usage()
    req_id = rest[0]
    agent = ""
    if "--agent" in rest:
        i = rest.index("--agent")
        agent = rest[i + 1] if i + 1 < len(rest) else ""
    if not agent:
        ident = _approver_identity()
        agent = str((ident or {}).get("name") or "")
    if not agent:
        print("没有认领：认不出身份（终端会话 / NEXUS_ZCODE_AGENT_NAME），或用 --agent <名> 指定", file=sys.stderr)
        return APPROVE_DENIED_EXIT
    ok, why = claim_request(req_id, agent)
    print(f"{req_id} -> {'claimed by ' + agent if ok else '没有认领：' + why}")
    return 0 if ok else APPROVE_DENIED_EXIT


# ---------------- 批次：申请带批次号，整批放行（任务 2612111840，用户 2026-12-11 第 8 条选 a） ----------------
# 一个批次 = 某个执行者事先声明的一段范围（通配符）加一个有效期，由用户整批批准。
# 批准之后，这个执行者在范围内、有效期内的操作不再逐条问，但每一次都留一条审计记录。
# 配置里没有 batch 段 = 功能整体关闭：不盖章、不放行，守卫的行为与从前完全一样。
# 守卫、命令行、邮件回信都调这一段，不各写一套。

BATCH_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{2,39}$")
# 永远不走批次的规则：钱、远程主机、数据库、凭据。写死在这里，配置里写进来也剔掉。
BATCH_NEVER_RULES = ("prod_ops", "db_write", "money_or_creds")
BATCH_HOURS_DEFAULT = 4.0
BATCH_HOURS_MAX = 12.0
# 守卫自己的文件（相对 Vault 根）。改这些等于改守卫本身，必须逐条看。
BATCH_GUARD_FILES = (
    "05-System/自动化脚本/pypi/nexusos-xdr/src/nexusos_xdr/hooks/sensitive_ops.py",
    "05-System/自动化脚本/pypi/nexusos-xdr/src/nexusos_xdr/hooks/sensitive_ops_guard.py",
    "05-System/自动化脚本/pypi/nexusos-xdr/src/nexusos_xdr/email_inbound.py",
    "05-System/自动化脚本/nexusos_xdr/etc/sensitive-ops.yaml",
    "05-System/自动化脚本/nexusos_xdr/sensitive-ops.sh",
    "05-System/自动化脚本/nexusos_xdr/etc/hooks/sensitive_ops.py",
    "05-System/自动化脚本/nexusos_xdr/etc/hooks/sensitive_ops_guard.py",
)
# 名字里带凭据字样的文件
BATCH_CRED_GLOBS = ("**/*cred*", "**/*secret*", "**/*token*", "**/.env", "**/*.pem", "**/*.key", "**/id_rsa*")
# 备注至少写这么多字（zcode2 主控 2026-12-11 补充）：整批批准、声明批次的授权面比单条大，
# 备注要写明授权来源——用户哪天的裁定、哪条会话。太短等于没写。
BATCH_NOTE_MIN = 20
# 整批批准、撤销、邮件拒绝批次做成之后往总线广播一条。广播只在动作成功之后发。
BROADCAST_URL = "http://127.0.0.1:19998/session/broadcast"

# 「主控给执行者声明」入口（任务 2612140138，用户 2026-12-14 01:23 裁定，未决池 #2776，LOOP 2612130225 授权清单 A7）：
# 派代码单之前，由主控按任务书的写入范围声明短时批次、别的执行者代批批准。能代声明的只有主控
# （AGENTS.md 核心身份里的主控名单），写死在代码里、不放进规则配置——配置是线上那一份，
# 读失败或写坏一个缩进都会让全机守卫拿不到规则（load_config 读不到就返回空规则）；
# 「永不走批次的规则」同样是写死在代码里的。
BATCH_DECLARERS = ("zcode", "zcode2", "zcode3")
DECLARE_DENIED_EXIT = 5   # 没资格代声明时的退出码（批次文件与台账什么都没改）
AGENT_NAME_RE = re.compile(r"^[a-z][a-z0-9]{1,19}$")   # 执行者名的样式：小写字母开头、小写字母与数字、2 到 20 个字符

# 主控自批口子（任务 2612181207，用户 2026-12-20 16:19 答复「8:授权」，会话 2612191412 第 8 项）：主控带
# --self-approve 给执行者声明批次，再带同一个开关自己批准。它补充 2026-12-14 的裁定（批的人与声明的人分开、
# 别的执行者代批），不带开关的批次照旧按 12-14 的走。两个边界与 BATCH_DECLARERS 同一个理由写死在代码里、
# 不放进线上那份规则配置：配置读失败的瞬间全机守卫拿不到规则（MEM#145821）。
# 时长上限四小时——NEXUS 小修单的实际用时：任务 2612181206 是 17:03–18:43，任务 2612181205 约 1.5 小时，
# 再加现行口径「任务时限加一小时」。要更长的批次走老路（不带开关，由用户或别的执行者批）。
SELF_APPROVE_HOURS_MAX = 4.0
# 口子到期时刻——用户授权时没说期限，主控取七天为保守值（会话 2612191412）。到期回到「批的人与声明的人
# 分开」的现状；续期要用户再授权、改这一行常量。
SELF_APPROVE_UNTIL = "2026-12-27T00:00:00+08:00"
# 自批只认 ZCode 自己的进程（任务 2612181208，主控 12-20 23:2x 裁定「祖源交叉核对」）：名字可以由环境变量给
# （NEXUS_ZCODE_AGENT_NAME 谁都能在自己进程里设），祖先链给不了——执行者的进程树里必有它自己的客户端程序
# （opencode、omp…）。所以带开关声明、带开关批准两道，除了名字，还要求祖先链里的客户端程序只有 zcode-cli 这一种；
# 脱离了进程树、判不出的调用同样按拒。
SELF_APPROVE_CLIENTS = ("zcode-cli",)


def _now() -> float:
    """当前时间戳。单独成一个函数：用例把「现在」换成替身时，不必去改 time 模块。"""
    return time.time()


def _self_approve_until():
    """口子到期时刻（带时区的 datetime）；常量写坏了（解析不了、没带时区）返回 None，调用方按已到期处理——
    不许因为常量写坏变成永不过期。"""
    try:
        until = datetime.fromisoformat(str(SELF_APPROVE_UNTIL).strip())
    except (TypeError, ValueError):  # silent: 常量写坏不是运行时的故障，按已到期处理，拒绝理由里会写明到期时刻
        return None
    return until if until.tzinfo is not None else None


def _is_self_approval(action, rec, actor) -> bool:
    """这一下是不是主控在批自己带标记代声明的批次（任务 2612181207）：是批准、批次带自批标记、
    批准人就是代声明它的主控（执行者）。真人或别的执行者批同一个批次，不算自批。"""
    return bool(action == "approve" and rec.get("self_approve")
                and rec.get("declared_by_kind") == "executor" and rec.get("declared_by")
                and rec.get("declared_by") == actor)


def batch_cfg(cfg=None) -> dict:
    """批次配置。没开（配置里没有 batch 段、配置读不到、段不是映射）返回空字典，调用方按关闭处理。"""
    cfg = cfg if cfg is not None else load_config()
    sec = cfg.get("batch")
    return sec if isinstance(sec, dict) else {}


def batch_rules(cfg=None) -> set:
    """允许走批次的规则编号。默认只有 nexus_config；写死排除的那几条即使写进配置也剔掉。"""
    sec = batch_cfg(cfg)
    if not sec:
        return set()
    rules = sec.get("rules")
    rules = rules if isinstance(rules, list) else ["nexus_config"]
    return {str(r) for r in rules if r and str(r) not in BATCH_NEVER_RULES}


def batch_limits(cfg=None) -> tuple:
    """(默认小时数, 上限小时数)。配置里给了就用配置的，但上限不超过写死的十二小时。"""
    sec = batch_cfg(cfg)

    def _num(value, default):
        try:
            return float(value)
        except (TypeError, ValueError):
            return default
    return (_num(sec.get("default_hours"), BATCH_HOURS_DEFAULT),
            min(_num(sec.get("max_hours"), BATCH_HOURS_MAX), BATCH_HOURS_MAX))


def batch_never_paths(cfg=None) -> list:
    """永不走批次的通配（都已展开成绝对路径）。

    用户目录下的一切、守卫自己的文件（两处副本与真身）、实际加载的那份规则配置、
    名字里带凭据字样的文件，再加上配置里 never_paths 追加的。
    """
    root = str(vault_root())
    here = Path(__file__).resolve()
    pats = [str(Path.home()) + "/**"]
    if root:
        pats += [root.rstrip("/") + "/" + p for p in BATCH_GUARD_FILES]
    pats += [str(here), str(here.parent / "sensitive_ops_guard.py"), str(here.parent.parent / "email_inbound.py")]
    try:
        pats.append(str(config_path()))
    except Exception:  # silent: 配置路径取不到就不把运行中的那份配置加进这份清单——仓内那份配置已经由 BATCH_GUARD_FILES 盖住  # noqa: BLE001 配置路径取不到就不把运行中的那份配置加进这份清单——仓内那份配置已经由 BATCH_GUARD_FILES 盖住
        pass
    extra = batch_cfg(cfg).get("never_paths")
    for x in (extra if isinstance(extra, list) else []):
        if isinstance(x, str) and x.strip():
            pats.append(_expand(x.strip()))
    pats += list(BATCH_CRED_GLOBS)
    return pats


def batch_path() -> Path:
    """批次文件：环境变量 NEXUS_SENSITIVE_BATCH_FILE（测试用）> ~/.nexus/xdr/sensitive-batches.json。"""
    env = os.environ.get("NEXUS_SENSITIVE_BATCH_FILE", "").strip()
    return Path(env or "~/.nexus/xdr/sensitive-batches.json").expanduser()


def load_batches() -> dict:
    """读批次文件，按批次号返回记录。文件不存在或坏了返回空表——按「没有批次」处理，不会变成放行。"""
    try:
        data = json.loads(batch_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    rows = data.get("batches") if isinstance(data, dict) else None
    return {str(b.get("batch_id")): b for b in (rows or []) if isinstance(b, dict) and b.get("batch_id")}


def _save_batches(batches: dict) -> None:
    p = batch_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(safe_text(json.dumps({"batches": list(batches.values())}, ensure_ascii=False, indent=1)),
                   encoding="utf-8")
    os.replace(tmp, p)


def batch_live(rec, now=None, statuses=("declared", "approved")) -> bool:
    """批次此刻是否有效：状态在给定的几种里，且没过期。过期按使用时的当前时间算，不是只在批准时算一次。"""
    if not isinstance(rec, dict) or rec.get("status") not in statuses or not rec.get("expires_at"):
        return False
    return _epoch(rec.get("expires_at")) > (time.time() if now is None else now)


def _inside(path, root) -> bool:
    p, r = os.path.realpath(str(path)), os.path.realpath(str(root))
    return p == r or p.startswith(r.rstrip("/") + "/")


def _never_hit(path, never) -> bool:
    real = os.path.realpath(str(path))
    return any(fnmatch.fnmatchcase(real, str(pat)) or fnmatch.fnmatchcase(str(path), str(pat)) for pat in never)


def _rel_under(path, root):
    """path 在 root 之下时，返回它相对 root 的那一段（两个都不去符号链接，只规整写法）；不在之下返回 None。"""
    p, r = os.path.normpath(str(path)), os.path.normpath(str(root)).rstrip("/")
    if p == r:
        return ""
    if p.startswith(r + "/"):
        return p[len(r) + 1:]
    return None


def batch_for_path(batches, agent, rid, path, cfg=None, statuses=("declared", "approved"), now=None):
    """找出这个执行者名下、此刻有效、范围盖住这条路径的批次；找不到返回 None。

    要同时成立：这条命中的规则允许走批次；路径拿得到；落在 Vault 根目录里面；
    不在永不走批次的范围里；匹配批次声明的某个通配；批次是他自己声明的、没过期。

    通配怎么比（任务 2612111844）：Vault 里的符号链接能让同一个路径的两种写法落在不同地方——
    规范路径（不去符号链接）落在通配里、真实路径（去过符号链接）落在通配外，或者反过来。
    只认其中一个，范围外的文件就能经符号链接被带进范围。所以两个都要命中同一个声明的通配。
    比的时候两个路径各自化成「相对 Vault 根」的形式：Vault 根自己如果是经符号链接到达的
    （比如 macOS 的 /tmp），两种写法只是前缀不同，普通文件不该因此放不了行。
    拿不准（路径不在根下、通配的前缀对不上哪个根）一律算不命中。
    """
    if not batches or not path or rid not in batch_rules(cfg):
        return None
    root = vault_root()
    if not str(root):
        return None
    real = os.path.realpath(path)
    if not _inside(real, root):
        return None
    norm = os.path.normpath(os.path.abspath(path))
    never = batch_never_paths(cfg)
    if _never_hit(norm, never) or _never_hit(real, never):
        return None
    norm_root = os.path.normpath(os.path.abspath(str(root)))     # Vault 根的写法
    real_root = os.path.realpath(str(root))                      # Vault 根去过符号链接的样子
    norm_rel = _rel_under(norm, norm_root)
    if norm_rel is None:
        norm_rel = _rel_under(norm, real_root)                   # 路径是按真实写法给的
    real_rel = _rel_under(real, real_root)
    if norm_rel is None or real_rel is None:
        return None                                              # 拿不准算不命中
    for bid in sorted(batches):
        rec = batches[bid]
        if (rec.get("agent") or "") != (agent or "") or not batch_live(rec, now, statuses):
            continue
        for pat in rec.get("paths") or []:
            rel = _rel_under(pat, norm_root)
            if rel is None:
                rel = _rel_under(pat, real_root)                 # 通配是按真实写法声明的
            if rel and fnmatch.fnmatchcase(norm_rel, rel) and fnmatch.fnmatchcase(real_rel, rel):
                return rec
    return None


def _note_text(value) -> str:
    """备注压成一行。"""
    return " ".join(str(value or "").split())


def batch_note_ok(note) -> bool:
    """备注够不够长（至少 BATCH_NOTE_MIN 个字）。"""
    return len(_note_text(note)) >= BATCH_NOTE_MIN


def broadcast_batch(action, rec, actor, source, sender="") -> str:
    """整批批准（approve）、撤销（revoke）、邮件拒绝批次（reject）做成之后，往总线广播一条：
    谁做的、哪个批次、谁声明的、范围与到期时间、授权来源。代声明的批次写「X 为 Y 声明的批次（任务 T）」。
    主控自己声明、自己批的带标记批次（任务 2612181207）换成一眼看得出是自批的说法，并带授权来源；
    其余情形的正文逐字不变。

    只在动作成功之后调。发不出去只把结果交给调用方，不回滚也不抛——动作本身已经落盘。
    备注里的 @ 换成全角：总线会把带点名的广播转给对应的会话，备注里顺带写的 @ 不该叫醒谁。
    署名取不到时退到 xdr（在登记表里）；调用方的名字不在登记表里时总线会拒收，结果如实返回。
    干跑开关（NEXUS_SENSITIVE_DRYRUN=1）下直接返回 "dryrun" 不发——与守卫本体的口径一致（任务 2612140155，
    上一单生成命令样例时两条广播真的发到了总线的根因就是这里没看开关）。
    """
    if os.environ.get("NEXUS_SENSITIVE_DRYRUN") == "1":
        return "dryrun"
    bid = str(rec.get("batch_id"))
    what = {"approve": "整批批准", "revoke": "撤销", "reject": "拒绝"}[action]
    origin = str(source or "").replace("@", "＠").strip() or "（没写授权来源）"
    subject = f"{rec.get('agent') or '?'} 声明的批次"
    if rec.get("declared_by"):
        subject = f"{rec['declared_by']} 为 {rec.get('agent') or '?'} 声明的批次"
    tail = ""
    if rec.get("task_ref"):
        tail += f"任务 {rec['task_ref']}；"
    tail += f"范围：{'、'.join(rec.get('paths') or [])}"
    text = (f"【敏感操作批次·{what}】{actor} {what}了 {subject} {bid}"
            f"（{tail}；到期 {rec.get('expires_at') or '?'}）。授权来源：{origin}")
    if _is_self_approval(action, rec, actor):
        text = (f"【敏感操作批次·主控自批】{actor} 自己声明、自己整批批准了给 {rec.get('agent') or '?'} 的批次 {bid}"
                f"（{tail}；到期 {rec.get('expires_at') or '?'}）。授权来源：{origin}")
    sender = (sender or "").strip() or "xdr"
    body = json.dumps({"sender": sender, "message": safe_text(text)[:1900], "msg_type": "warning"},
                      ensure_ascii=False).encode()
    try:
        with urllib.request.urlopen(urllib.request.Request(BROADCAST_URL, data=body,
                                                           headers={"Content-Type": "application/json"}), timeout=5) as resp:
            return f"ok {resp.status}"
    except Exception as e:                       # silent: 发不出去只把结果交给调用方，由调用方决定要不要提示  # noqa: BLE001 发不出去只把结果交给调用方，由调用方决定要不要提示
        return f"err {type(e).__name__}"


def _scrub_cred_values(text: str) -> str:
    """把凭据值字面量换成占位——复用⑭的 _CRED_VALUE_RES（cred_/sk-/AKIA/gh…/xox…/JWT/私钥块），不另写一套形状表。
    guard 的 _mask 只换家目录与截断，不打码凭据值；广播告警面比事件流广，进正文前必须先过这一道。"""
    s = str(text or "")
    for rx in _CRED_VALUE_RES:
        s = rx.sub("<凭据已隐去>", s)
    return s


def post_req_alert(req_id: str, rule: str, agent: str, masked_text: str, url: str = "") -> str:
    """守卫出 REQ 时给主控的总线 alert（任务 2612181232 E4）。

    主控侧此前靠轮询窗看申请台账（12-21 实测三次各等 4 分钟）；这里把「有申请待批」变成一条广播 alert，
    消息只带申请号 / 规则 / 申请人 / 打码后的对象（调用方先 _mask，这里再按字面量打码凭据值），批准命令附在消息里。
    由守卫的出站子进程调用（钩子进程不等它）。地址可用 NEXUS_SENSITIVE_ALERT_URL 覆盖（测试用），缺省总线广播端点。
    发不出去只回报一句——申请本身不依赖这条告警。
    """
    explicit_url = (url or "").strip()   # 只有调用方显式给了地址（测试指假端点）才传给路由器；缺省地址由路由器按自己的总线配置取
    sender = (agent or "").strip() or "xdr"
    shown = _scrub_cred_values(masked_text)[:80]
    text = (f"@主控 守卫待批 {req_id}（规则 {rule}；申请人 {sender}；对象：{shown}）"
            f"——批准：bash 05-System/自动化脚本/nexusos_xdr/sensitive-ops.sh approve {req_id} --note \"<授权来源>\"")
    # 2612181233 G 组：这里同时是审批路由器的入队点——先入队+路由（点名最闲在线主控 / 用户摘要池），
    # 路由器自己发那条点名告警；路由器导入失败（包不可达的钩子环境）才退回原来的直发广播。
    if explicit_url:
        os.environ["NEXUS_SENSITIVE_ALERT_URL"] = explicit_url
    try:
        import nexusos_xdr.approval_router as _ar
        res = _ar.enqueue(req_id, rule, sender, shown)
        state, target = res.get("state", "?"), res.get("target", "")
        if str(res.get("alert", "")).startswith("err"):
            return f"err router-alert {res.get('alert', '')[:40]} state={state}"
        return f"ok routed->{target or state}"
    except Exception as e:  # noqa: BLE001 — 路由器不可用时退回直发广播（告警是附带品，申请本身不依赖它）
        url = explicit_url or os.environ.get("NEXUS_SENSITIVE_ALERT_URL", "").strip() or BROADCAST_URL
        body = json.dumps({"sender": sender, "msg_type": "alert", "message": safe_text(text)[:1900]},
                          ensure_ascii=False).encode()
        try:
            with urllib.request.urlopen(urllib.request.Request(url, data=body,
                                                               headers={"Content-Type": "application/json"}), timeout=3) as resp:
                return f"ok {resp.status} fallback:{type(e).__name__}"
        except Exception as e2:  # silent: 发不出去只把结果交给调用方  # noqa: BLE001
            return f"err {type(e2).__name__}"


def batch_declare(batch_id, paths, reason, hours=None, agent="", cfg=None,
                  declared_by="", declared_by_kind="", task_ref="", self_approve=False):
    """声明一个批次，返回 (记录, None)；校验不过返回 (None, 说明)，这时不写任何东西。
    代声明（declared_by 非空）时记录里多三个字段；不代声明时不多字段（任务 2612140138）。
    带自批标记（self_approve，任务 2612181207）只用在主控给执行者代声明的批次上：时长不给按四小时、
    不能超过四小时，到期时刻取「现在加时长」与口子到期时刻里先到的那个，口子已到期就不能声明；
    记录再多的一个 self_approve 字段放在最后——不带标记的记录逐字不变。"""
    batch_id = str(batch_id or "").strip()
    if not BATCH_ID_RE.match(batch_id):
        return None, "批次号格式不对：只能用小写字母、数字、连字符；第一个字符是字母或数字；3 到 40 个字符"
    items = []
    for raw in (paths if isinstance(paths, (list, tuple)) else [paths]):
        for one in str(raw or "").replace("，", ",").split(","):
            one = one.strip()
            if one:
                items.append(_expand(one))
    if not items:
        return None, "至少要给一个通配（--paths）"
    reason = _note_text(reason)
    if not reason:
        return None, "要写理由（--reason），并写明授权来源（用户哪天的裁定、哪条会话）"
    if not batch_note_ok(reason):
        return None, (f"理由太短（{len(reason)} 字，至少 {BATCH_NOTE_MIN} 字）："
                      "要写清这一批是哪次裁定、哪条会话同意改的")
    default_hours, max_hours = batch_limits(cfg)
    if hours is None:
        hours = SELF_APPROVE_HOURS_MAX if self_approve else default_hours
    try:
        hours = float(hours)
    except (TypeError, ValueError):
        return None, f"时长不是数字：{hours}"
    if hours <= 0 or hours > max_hours:
        return None, f"时长要在 0 到 {max_hours:g} 小时之间（不给按 {default_hours:g} 小时）"
    until = None
    if self_approve:
        # 两道时间限制都在声明这一步把住（任务 2612181207）：免得出现「声明成功、自批被拒」的不一致
        if not declared_by or declared_by_kind != "executor":
            return None, "自批标记只能由主控名单里的执行者用在代声明的批次上（要带 --agent）"
        until = _self_approve_until()
        if until is None or _now() >= until.timestamp():
            return None, (f"主控自批的口子已在 {SELF_APPROVE_UNTIL} 到期，不能声明带自批标记的批次"
                          "：续期要用户重新授权")
        if hours > SELF_APPROVE_HOURS_MAX:
            return None, (f"带自批标记的批次时长不能超过 {SELF_APPROVE_HOURS_MAX:g} 小时（现在 {hours:g} 小时）："
                          "依据是 NEXUS 小修单的实际用时（任务 2612181206 用了约 1 小时 40 分、"
                          "任务 2612181205 约 1.5 小时，再加「任务时限加一小时」）；"
                          "要更长的批次走老路——不带自批标记，由用户或别的执行者批")
    root = vault_root()
    if not str(root):
        return None, "找不到 Vault 根目录，没法声明批次"
    never = batch_never_paths(cfg)
    fixed_never = [n for n in never if not any(c in n for c in "*?[")]
    fixed = []
    for pat in items:
        if not os.path.isabs(pat):
            # 相对写法（05-System/NEXUS-CONSTRAINT/**）按 Vault 根理解；存下来的是展开后的绝对路径
            pat = str(Path(str(root)) / pat)
        if not _inside(pat, root):
            return None, f"通配不在 Vault 根目录里面：{pat}"
        fixed.append(pat)
        cut = len(pat)
        for c in "*?[":
            cut = min(cut, pat.find(c) if pat.find(c) >= 0 else len(pat))
        head = pat[:cut]
        if not _inside(head, root):
            return None, f"通配不在 Vault 根目录里面：{pat}"
        if _never_hit(head, never):
            return None, f"通配落在永不走批次的范围里（用户目录、守卫自己的文件、带凭据字样的文件）：{pat}"
        for concrete in fixed_never:
            if fnmatch.fnmatchcase(concrete, pat):
                return None, f"通配盖住了守卫自己的文件，范围要写得更窄：{pat}"
    batches = load_batches()
    if batch_id in batches:
        return None, f"批次号已经用过：{batch_id}（{batches[batch_id].get('status')}，声明于 {batches[batch_id].get('declared_at')}）"
    rec = {"batch_id": batch_id, "agent": agent, "paths": fixed, "reason": reason,
           "declared_at": now_iso(), "hours": hours,
           "expires_at": (datetime.now(timezone.utc) + timedelta(hours=hours)).isoformat(timespec="seconds"),
           "status": "declared"}
    if until is not None:
        # 到期时刻封顶在口子到期时刻：口子一关，带标记的批次跟着失效
        rec["expires_at"] = min(datetime.fromisoformat(rec["expires_at"]), until).isoformat(timespec="seconds")
    if declared_by:
        rec["declared_by"] = declared_by
        rec["declared_by_kind"] = declared_by_kind
        rec["task_ref"] = task_ref
    if self_approve:
        rec["self_approve"] = True
    batches[batch_id] = rec
    _save_batches(batches)
    return rec, None


def _append_status(req_id, status, note, actor, cfg=None):
    """与 set_status 写出的记录同形（申请号、状态、时间、谁、备注），只是认调用方给的配置。"""
    append_request({"req_id": req_id, "status": status, "at": now_iso(), "actor": actor, "note": note}, cfg=cfg)


def batch_approve(batch_id, note="", actor=None, cfg=None):
    """整批批准：批次改成已批准，它名下待批的申请逐条批准。返回 (记录, 说明, 逐条批准的申请编号)。"""
    batches = load_batches()
    rec = batches.get(str(batch_id))
    if not rec:
        return None, f"不存在: {batch_id}", []
    if rec.get("status") == "approved":
        return None, f"{batch_id} 已经批准过（{rec.get('approved_at')}）", []
    if rec.get("status") != "declared":
        return None, f"{batch_id} 当前状态是 {rec.get('status')}，不能批准", []
    if not batch_live(rec):
        return None, f"{batch_id} 已经过期（{rec.get('expires_at')}），要重新声明", []
    actor = actor or os.environ.get("USER", "user")
    rec.update({"status": "approved", "approved_at": now_iso(), "actor": actor, "approve_note": note})
    _save_batches(batches)
    whole = f"批次 {batch_id} 整批批准" + (f"：{note}" if note else "")
    done = []
    for rid, r in load_requests(cfg=cfg).items():
        if r.get("status") == "pending" and r.get("batch_id") == batch_id:
            _append_status(rid, "approved", whole, actor, cfg)
            done.append(rid)
    return rec, None, done


def batch_revoke(batch_id, note="", actor=None, cfg=None, reject_pending=False):
    """撤销（或拒绝）一个批次：状态改成已撤销。reject_pending 为真时，它名下待批的申请逐条拒绝。

    返回 (记录, 说明)。已经撤销过的原样返回，不重复写。
    """
    batches = load_batches()
    rec = batches.get(str(batch_id))
    if not rec:
        return None, f"不存在: {batch_id}"
    if rec.get("status") == "revoked":
        return rec, None
    actor = actor or os.environ.get("USER", "user")
    rec.update({"status": "revoked", "revoked_at": now_iso(), "actor": actor, "revoke_note": note})
    _save_batches(batches)
    if reject_pending:
        whole = f"批次 {batch_id} 被拒绝" + (f"：{note}" if note else "")
        for rid, r in load_requests(cfg=cfg).items():
            if r.get("status") == "pending" and r.get("batch_id") == batch_id:
                _append_status(rid, "rejected", whole, actor, cfg)
    return rec, None


def batch_counts(batch_id, cfg=None):
    """这个批次下待批几条、已按批次放行几条。"""
    pend = passed = 0
    for r in load_requests(cfg=cfg).values():
        if r.get("batch_id") != batch_id:
            continue
        if r.get("status") == "pending":
            pend += 1
        elif r.get("status") == "auto":
            passed += 1
    return pend, passed


# ---------------- 终端会话（任务 2612140185，未决池 #2883）----------------
# 执行者在自己的窗格里跑命令行（approve / batch begin）时，环境变量与会话映射表往往都没有，身份解析落到缺省、
# 名字被清空——这就是「执行者会话但认不出名字」。窗格归属是内核事实：沿祖先链取控制终端，看它落在默认套接字
# tmux 服务的哪个窗格里，窗格所在会话名就是执行者名。口径与客户端 nexus_env.terminal_agent_session() 一致：
# 问 tmux 时显式用默认套接字并剥掉环境里的 TMUX（那是进程自己能改的变量），登记表只用来排除「不是登记在册的
# 执行者会话」。失败取舍相反：登记表查不了时那边按窗格绑定身份，这里按认不出拒绝——守卫这里放行的是「谁能批」。

def _default_run(cmd, timeout=3):
    """子进程查询（真实实现）。tmux 一律显式 -S 默认套接字并剥掉环境里的 TMUX；出错返回空串。"""
    try:
        env = os.environ
        if cmd and cmd[0] == "tmux":
            env = {k: v for k, v in os.environ.items() if k != "TMUX"}
            cmd = ["tmux", "-S", f"/tmp/tmux-{os.getuid()}/default", *cmd[1:]]
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout, env=env).stdout
    except Exception:  # silent: 查不到就当没有，上层按认不出处理（拒绝）  # noqa: BLE001 查不到就当没有，上层按认不出处理（拒绝）
        return ""


def _tmux_pane_sessions(run=None) -> dict:
    """默认套接字上 tmux 服务的窗格清单：{终端名(不含 /dev/): 会话名}。服务不在 → 空。"""
    run = _default_run if run is None else run
    out = run(["tmux", "list-panes", "-a", "-F", "#{pane_tty} #{session_name}"])
    panes = {}
    for line in out.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[0].startswith("/dev/"):
            panes[parts[0][5:]] = parts[1]
    return panes


def _registry_ok(sess) -> bool:
    """登记表核验：是登记在册的执行者会话（主控会话不算）。登记表导入或查询出错 → False（守卫路径宁可拒）。"""
    try:
        from nexusos_xdr.agents import get_agent_status, may_orchestrate
        return get_agent_status(sess) is not None and not may_orchestrate(sess)
    except Exception:  # silent: 查不了登记表就不认这个名字  # noqa: BLE001 查不了登记表就不认这个名字
        return False


def _terminal_session(run=None, chain=None, registry=None):
    """本进程所在的执行者 tmux 会话名；不在这样的会话里返回 None。run / chain / registry 是用例注入点。

    环境变量 NEXUS_SENSITIVE_NO_TERMINAL_SESSION=1 关掉这一层（用例与无人值守用）：关掉只会更严——
    名字解析不出来的执行者照旧按认不出拒绝，不会多放行任何人。"""
    if os.environ.get("NEXUS_SENSITIVE_NO_TERMINAL_SESSION") == "1":
        return None
    run = _default_run if run is None else run
    registry = _registry_ok if registry is None else registry
    try:
        panes = _tmux_pane_sessions(run)
        if not panes:
            return None
        chain = _ancestor_chain() if chain is None else chain
        for pid, _ppid, _names in chain:
            tty = run(["ps", "-o", "tty=", "-p", str(pid)]).strip()
            if not tty or tty.startswith("?"):
                continue
            sess = panes.get(tty.removeprefix("/dev/"))
            if sess:
                return sess if registry(sess) else None
    except Exception:  # silent: 任何一步出错都当认不出  # noqa: BLE001 任何一步出错都当认不出
        return None
    return None


def _cli_identity() -> tuple:
    """命令行里的执行者身份：环境变量 > 会话映射表 > 终端会话 > 缺省（前两层借用守卫现成的解析，不另写一套）。

    终端会话这一层是任务 2612140185 加的：执行者窗格里前两样往往都没有，落到缺省就成了「认不出名字」，
    approve / batch begin 全被拒。解析出来之后判定表一字不改：申请人≠审批人、声明人名单、自批拒绝照旧。"""
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent))
        import sensitive_ops_guard as _g
        name, source = _g._resolve_identity({})
        if source == "default":
            sess = _terminal_session()
            if sess:
                return sess, "terminal-session"
        return name, source
    except Exception:
        # 身份链任何一环出错都会退到缺省身份（zcode / default）：这是降级，要让人看见，不能不出声
        logger.exception("执行者身份解析出错，按缺省身份处理（zcode / default）")
        return "zcode", "default"


def _cli_actor(caller, source) -> tuple:
    """命令行里做这件事的人：(记进记录与广播的名字, 给总线署名的名字)。

    身份解析到了执行者，就记执行者的名字——主控在会话里跑批准命令时，记录里写的是它，不是登录名；
    没解析到（用户在终端里跑）记系统用户名，这时不给署名（缺省的 zcode 不是它本人），广播退到 xdr。
    """
    if source == "default":
        return os.environ.get("USER", "user"), ""
    return caller, caller


def _flag_value(args, flag, default=""):
    if flag in args:
        i = args.index(flag)
        return args[i + 1] if i + 1 < len(args) else default
    return default


def _cli_batch_begin(args) -> int:
    """batch begin <批次号> --hours N --paths "<通配>,<通配>" --reason "<理由>" [--agent 执行者名 --task 任务号]
    校验不过就报错退出，不写记录。理由必填、至少 BATCH_NOTE_MIN 个字，要写明授权来源（用户哪天的裁定、哪条会话）。
    带 --agent = 主控给执行者声明（任务 2612140138）：只有主控名单里的名字能代声明，必须带 --task；
    记录里的 agent 是执行者，另多 declared_by/declared_by_kind/task_ref 三个字段。不带 --agent 与从前逐字相同。
    主控自批（任务 2612181207，用户 2026-12-20「8:授权」）：代声明的命令再加 --self-approve，标记这个批次可以由
    代声明它的主控自己批准。三句边界写死在代码里（SELF_APPROVE_HOURS_MAX、SELF_APPROVE_UNTIL）：
    限 NEXUS 系统文件（永不走批次的那几类规则与守卫自己的文件照旧逐条问）；批次不超过四小时；
    口子到期日 2026-12-27，到期回到由别的执行者批。不带 --agent 而带这个开关一律拒绝、什么都不写。
    """
    if not args:
        return _usage()
    batch_id, args = args[0], args[1:]
    hours = _flag_value(args, "--hours")
    paths = _flag_value(args, "--paths")
    reason = _flag_value(args, "--reason")
    target = _flag_value(args, "--agent")
    task_ref = _flag_value(args, "--task")
    self_flag = "--self-approve" in args
    cfg = load_config()
    if not batch_rules(cfg):
        print("声明失败：批次功能没开（规则配置里没有 batch 段，或者配置读不到）")
        return 2
    if "--agent" in args and not target:
        print("没有声明：--agent 后面要跟执行者名（小写字母开头、小写字母与数字、2 到 20 个字符）")
        return 2
    agent, _source = _cli_identity()
    declared_by, declared_by_kind = "", ""
    if target:
        ident = _approver_identity()
        ok, why, _how = _check_declarer(target, ident)
        if not ok:
            _audit_approve("proxy_declare_denied", f"批次 {batch_id}", str(target).strip(), ident, reason=why)
            print(f"没有声明：{why}（批次 {batch_id}，目标 {str(target).strip()}；批次文件与台账里什么都没改）", file=sys.stderr)
            return DECLARE_DENIED_EXIT
        if self_flag:      # 自批标记只能由主控自己的进程来打（任务 2612181208）：祖先链里有别的客户端程序、或判不出，都拒，什么都不写
            ok, why = _self_approve_ancestry(ident)
            if not ok:
                print(f"声明失败：{why}（调用方名字 {ident['name'] or '（只有执行者才有）'}，"
                      f"名字来路 {ident.get('name_source') or '（无）'}）——自批标记只能由主控自己的进程打")
                return 2
        if not str(task_ref).strip():
            print("没有声明：给执行者声明批次要带 --task 任务号（代批的人要能拿它对照任务书的写入范围）")
            return 2
        if not AGENT_NAME_RE.match(str(target).strip()):
            print(f"没有声明：--agent 的值不合执行者名的样式（小写字母开头、小写字母与数字、2 到 20 个字符）：{target}")
            return 2
        agent = str(target).strip()
        declared_by = ident["name"] if ident["kind"] == "executor" else ident["user"]
        declared_by_kind = ident["kind"]
        task_ref = " ".join(str(task_ref).strip().split())[:80]
    # 命令行参数是系统按字节给的，不合法字节会被解成孤立代理项：入口先规范化，
    # 免得写回批次文件与广播正文时抛 UnicodeEncodeError（任务 2612132156）。
    paths, reason = safe_text(paths), safe_text(reason)
    rec, err = batch_declare(batch_id, [p for p in paths.split(",")], reason,
                             hours=None if hours == "" else hours, agent=agent, cfg=cfg,
                             declared_by=declared_by, declared_by_kind=declared_by_kind, task_ref=task_ref,
                             self_approve=self_flag)
    if err:
        print(f"声明失败：{err}")
        return 2
    print(safe_text(json.dumps(rec, ensure_ascii=False)))
    return 0


def _cli_batch_list() -> int:
    batches = load_batches()
    if not batches:
        print("（没有批次）")
        return 0
    for bid in sorted(batches, key=lambda b: str(batches[b].get("declared_at"))):
        rec = batches[bid]
        pend, passed = batch_counts(bid)
        flag = rec.get("status") or ""
        if flag in ("declared", "approved") and not batch_live(rec):
            flag += "（已过期）"
        tail = ""
        if rec.get("declared_by"):
            tail = f"（{rec['declared_by']} 代声明，任务 {rec.get('task_ref') or '（没写）'}）"
        if rec.get("self_approve"):
            tail += "（自批）"          # 带自批标记的批次行尾多一段（任务 2612181207）；不带标记的行逐字不变
        print(f"{bid}  {rec.get('agent', '')}  {flag}  到期 {rec.get('expires_at', '')}  "
              f"待批 {pend}  已放行 {passed}  范围 {'、'.join(rec.get('paths') or [])}{tail}")
    return 0


def _cli_batch_revoke(args) -> int:
    """batch revoke <批次号> --note "<理由>"：声明它的执行者、用户本人、代声明它的主控可以撤；
    主控名单里的执行者还能清理**已经过期**的批次（任务 2612181172，池 #3058③）——没过期的照旧只有前三种人能撤。

    用户本人在终端里跑这条命令时取不到执行者身份（缺省值），按缺省身份认；
    撤销只会让守卫更严，这一头放宽是安全的。
    做成之后往总线广播一条（谁撤的、哪个批次、备注里写的授权来源）。
    """
    if not args:
        return _usage()
    batch_id, args = args[0], args[1:]
    rec = load_batches().get(batch_id)
    if not rec:
        print(f"不存在: {batch_id}")
        return 3
    caller, source = _cli_identity()
    cleaner = ""                                       # 主控清理过期批次时记下主控名：备注、审计、广播里都带上
    if (rec.get("agent") or "") != caller and source != "default":
        ident = _approver_identity()
        declarer = bool(ident["kind"] == "executor" and ident["name"]
                        and rec.get("declared_by_kind") == "executor"
                        and rec.get("declared_by") == ident["name"])
        orchestrator = bool(ident["kind"] == "executor" and ident["name"] in BATCH_DECLARERS)
        if not declarer:
            if orchestrator and not batch_live(rec):
                cleaner = ident["name"]
            else:
                why = f"不能撤销：批次 {batch_id} 是 {rec.get('agent')} 声明的，你是 {caller}"
                if orchestrator:
                    why += "；主控只能清理已经过期的批次，这一个还在有效期内"
                print(why)
                return 4
    changed = rec.get("status") != "revoked"           # 已经撤销过的原样成功，不重复广播
    actor, sender = _cli_actor(caller, source)
    note = _flag_value(args, "--note")
    if cleaner:
        note = f"主控 {cleaner} 清理过期批次（到期 {rec.get('expires_at')}）" + (f"：{note}" if note else "")
        _audit_approve("batch_revoke_orchestrator", f"批次 {batch_id}", rec.get("agent"), ident, reason=note)
    rec, err = batch_revoke(batch_id, note=note, actor=actor)
    if err:
        print(err)
        return 3
    print(f"{batch_id} 已撤销")
    if changed:
        print("广播：" + broadcast_batch("revoke", rec, actor, rec.get("revoke_note"), sender=sender), file=sys.stderr)
    return 0


# ---------------- 批准时的调用方校验（任务 2612121025，未决池 #2445）----------------
# 用户裁定：批准命令加硬校验——非申请人才能批。「谁在批」靠进程祖先链认，不只靠环境变量：
# 执行者在自己的命令行里跑批准命令时，环境变量与会话映射表往往都没有，光靠它们会落到缺省值、被当成系统用户。
# 祖先链里出现任何一家的客户端程序 → 执行者；祖先是普通终端 → 真人；拿不准 → 按认不出处理（拒绝）。
# 驳回命令不在这道校验里；用户回信批准走 email_inbound，不经这里。

APPROVE_DENIED_EXIT = 5      # 批准被调用方校验拒绝时的退出码（申请与批次的状态都没变）
ALLOW_DENIED_EXIT = 5        # 授权名单的「加」被调用方校验或时长上限拒绝时的退出码（名单没变）

# 各家客户端程序名（ps 的程序名或命令的第一个词，都已小写）。依据见任务 2612121025 的报告：
# 启动脚本 ~/.hermes/scripts/tool-start.d/*.sh 里的 TOOL_CMD 与 TOOL_PROCESS_MATCH，加 2026-12-12 10:30 的进程表。
CLIENT_PROGRAMS = frozenset({
    "atomcode",             # ac
    "claude",               # claude
    "codewhale",            # ds、ds2
    "kimi", "kimi-code",    # kimi、kimi2
    "opencode",             # oc、oc-review
    "omp",                  # omp
    "zcode-cli",            # ZCode 的命令行会话
    "cursor-agent",         # cursor
})
# 普通终端这条路上的程序：壳、登录、终端复用器、终端程序、编辑器与桌面应用、系统启动项
HUMAN_SHELLS = frozenset({"python3", "python", "bash", "sh", "zsh", "-zsh", "-bash", "dash", "fish", "tcsh", "login", "sudo"})
HUMAN_HOSTS = frozenset({"terminal", "iterm", "iterm2", "tmux", "screen", "warp", "ghostty", "kitty", "alacritty",
                         "wezterm", "sshd", "cursor", "zcode", "code", "launchd", "loginwindow"})
HUMAN_HOST_PREFIXES = ("cursor helper: terminal", "zcode helper", "code helper", "iterm")   # 只按前缀认的那几个
# 「确实是终端」的锚点：launchd 与 loginwindow 谁的祖先链里都有，不能当锚点
_HUMAN_ANCHORS = HUMAN_HOSTS - {"launchd", "loginwindow"}
EVENT_URL_ENV = "NEXUS_SENSITIVE_EVENT_URL"      # 只改事件寄到哪，不是授权开关
APPROVE_EVENT_URL = "http://127.0.0.1:19998/session/event"


def _proc_names(pid):
    """这一步进程的 (父进程号, 程序名集合)。程序名取三处：ps 的程序名、命令的第一个词、命令里像脚本路径的第二个词；都小写。"""
    def _col(name):
        try:
            return subprocess.run(["ps", "-o", name + "=", "-p", str(pid)], capture_output=True, text=True, timeout=3).stdout.strip()
        except Exception:  # silent: 取不到这一列就当没有，上层按认不出处理（拒绝），原因写进依据  # noqa: BLE001 取不到这一列就当没有，上层按认不出处理（拒绝），原因写进依据
            return ""
    args = _col("args").split()
    names = {os.path.basename(_col("comm")).lower(), os.path.basename(args[0]).lower() if args else ""}
    if len(args) > 1 and not args[1].startswith("-") and ("/" in args[1] or args[1].endswith((".js", ".mjs", ".cjs", ".py"))):
        names.add(os.path.basename(args[1]).lower())
    try:
        ppid = int(_col("ppid") or 0)
    except ValueError:
        ppid = 0
    return ppid, {n for n in names if n}


def _ancestor_chain(limit=40):
    """从这个进程的父进程往上找祖先：[(进程号, 父进程号, 程序名集合)]，到头或找满 limit 步为止。用例换成替身。

    本脚本自己不算一环（任务 2612130227）：它的命令行是「python3 …/sensitive_ops.py …」，程序名里有
    sensitive_ops.py，既不是壳也不是终端。从前从这个进程自己起步，真人在终端里跑批准命令，
    每一回都被判成「有认不得的程序」而拒绝。"""
    chain, pid = [], os.getppid()
    for _ in range(limit):
        ppid, names = _proc_names(pid)
        if not names and ppid <= 0:
            break
        chain.append((pid, ppid, tuple(sorted(names))))
        if ppid <= 0 or ppid == pid:
            break
        pid = ppid
    return chain


def _approver_kind(chain=None) -> tuple:
    """调用方是谁：(类别, 依据)。类别三种——executor（祖先链里有客户端程序）、human（从普通终端来）、
    unknown（拿不准：取不到祖先链、有认不得的程序、没有终端这类锚点）。

    本脚本自己那一环不算（任务 2612130227）：只按进程号认自己——别的进程哪怕也叫 sensitive_ops.py，
    照旧算认不得的程序，不放松。"""
    chain = _ancestor_chain() if chain is None else chain
    chain = [link for link in chain if link[0] != os.getpid()]
    flat = [n for _pid, _ppid, names in chain for n in names]
    clients = sorted(n for n in flat if n in CLIENT_PROGRAMS)
    if clients:
        return "executor", "祖先链里有客户端程序 " + "、".join(clients)
    if not flat:
        return "unknown", "取不到祖先链"
    odd = sorted(n for n in flat if n not in HUMAN_SHELLS and n not in HUMAN_HOSTS
                 and not n.startswith(HUMAN_HOST_PREFIXES))
    if odd:
        return "unknown", "祖先链里没有客户端程序，但有认不得的程序 " + "、".join(odd) + "，按认不出处理"
    if not any(n in _HUMAN_ANCHORS or n.startswith(HUMAN_HOST_PREFIXES) for n in flat):
        return "unknown", "祖先链里没有终端这类锚点（只有 " + "、".join(sorted(set(flat))) + "），按认不出处理"
    return "human", "祖先链从普通终端来：" + " ← ".join("/".join(names) for _p, _pp, names in chain)


def _chain_clients(chain) -> list:
    """祖先链里出现过的客户端程序（去重、排序）。本脚本自己那一环不算（口径同 _approver_kind）。"""
    flat = [n for pid, _ppid, names in chain if pid != os.getpid() for n in names]
    return sorted({n for n in flat if n in CLIENT_PROGRAMS})


def _approver_identity(chain=None) -> dict:
    """批准命令的调用方：类别、名字（只有执行者才取，按环境变量 > 会话映射 > 认不出）、名字来路、系统用户名、依据，
    外加祖先链里的客户端程序 clients（任务 2612181208：主控自批的祖源核对看它）。"""
    chain = _ancestor_chain() if chain is None else chain
    kind, basis = _approver_kind(chain)
    name, source = "", "none"
    if kind == "executor":
        name, source = _cli_identity()
        if source == "default":
            name, source = "", "unknown"
    return {"kind": kind, "name": name, "name_source": source,
            "user": os.environ.get("USER", "user"), "basis": basis, "clients": _chain_clients(chain)}


def _check_approver(applicant, ident) -> tuple:
    """判定表：返回 (允许?, 拒绝原因, 情形)。情形五种——self、executor-unnamed、unknown、executor-proxy、human。"""
    applicant = str(applicant or "").strip()
    if ident["kind"] == "unknown":
        return False, "调用方判不出是真人还是执行者（%s）：拿不准按认不出处理，拒绝" % ident["basis"], "unknown"
    if ident["kind"] == "executor":
        if not ident["name"]:
            return False, "调用方是执行者会话但认不出名字（%s）：没法证明不是申请人，拒绝" % ident["basis"], "executor-unnamed"
        if ident["name"] == applicant:
            return False, "调用方 %s 就是申请人：不能批自己的申请" % ident["name"], "self"
        return True, "", "executor-proxy"
    return True, "", "human"


def _check_declarer(target, ident) -> tuple:
    """判定表（任务 2612140138）：调用方能不能给 target 声明批次。返回 (允许?, 拒绝原因, 情形)。
    只有主控名单里的名字能代声明；执行者之间、主控之间、给自己，都不行；真人可以（给主控代声明同样拒绝）。"""
    target = str(target or "").strip()
    if ident["kind"] == "unknown":
        return False, "调用方判不出是真人还是执行者（%s）：拿不准按认不出处理，拒绝" % ident["basis"], "unknown"
    if ident["kind"] == "executor":
        if not ident["name"]:
            return False, "调用方是执行者会话但认不出名字（%s）：没法证明是主控，拒绝" % ident["basis"], "executor-unnamed"
        if ident["name"] == target:
            return False, "调用方 %s 就是本人：给自己声明不用带 --agent" % ident["name"], "self"
        if ident["name"] not in BATCH_DECLARERS:
            return False, "调用方 %s 不在主控名单里（%s）：只有主控能给执行者声明批次" % (ident["name"], "、".join(BATCH_DECLARERS)), "not-declarer"
        if target in BATCH_DECLARERS:
            return False, "目标 %s 在主控名单里：主控之间不代声明" % target, "target-is-declarer"
        return True, "", "executor-declarer"
    if target in BATCH_DECLARERS:
        return False, "目标 %s 在主控名单里：主控之间不代声明" % target, "target-is-declarer"
    return True, "", "human"


def _audit_approve(event, ref, applicant, ident, reason="", cfg=None, name_source=None) -> None:
    """往申请台账追加一行审计。不带申请号：台账按申请号折叠，带上会把审计并进那条申请的状态记录里。

    basis 是祖源依据，每一行都带；name_source（名字来路）只有主控自批两道的审计才带（任务 2612181208）——
    不传就不写这个键，其余路径的审计行逐字不变。"""
    approver = ident.get("name") if ident.get("kind") == "executor" else ident.get("user")
    row = {"audit": event, "ref": str(ref), "applicant": str(applicant or ""),
           "approver": approver or "（认不出名字）", "approver_kind": ident.get("kind"),
           "reason": reason, "basis": str(ident.get("basis") or "")[:200], "at": now_iso()}
    if name_source is not None:
        row["name_source"] = name_source
    append_request(row, cfg=cfg)


def _notify_proxy_approve(ref, applicant, ident) -> str:
    """执行者代批：往总线发一条事件，只有申请号、申请人、调用方名。发不出去只回一句说明，不影响批准。"""
    body = json.dumps({"agent": ident["name"], "type": "sensitive_approve_proxy",
                       "detail": f"执行者代批 {ref}：申请人 {applicant or '（空）'}，批准人 {ident['name']}"},
                      ensure_ascii=False).encode()
    try:
        req = urllib.request.Request(os.environ.get(EVENT_URL_ENV) or APPROVE_EVENT_URL, data=body,
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=3) as resp:
            return f"ok {resp.status}"
    except Exception as e:  # silent: 发不出去只回一句说明，批准结果不受影响  # noqa: BLE001 发不出去只回一句说明，批准结果不受影响
        return f"err {type(e).__name__}"


def _warn_proxy(ref, applicant, ident) -> None:
    """执行者代批要显眼：标准错误打一行醒目提示，再往总线发一条事件。"""
    print(f"⚠️ 执行者代批：{ref} 的申请人是 {applicant or '（空）'}，批准人是你（{ident['name']}）；依据：{ident['basis']}",
          file=sys.stderr)
    print("事件：" + _notify_proxy_approve(ref, applicant, ident), file=sys.stderr)


def _self_approve_ancestry(ident) -> tuple:
    """主控自批的祖源核对（任务 2612181208）：祖先链里的客户端程序只有 ZCode 的 zcode-cli 才算主控自己的进程。

    名字可以由环境变量给（NEXUS_ZCODE_AGENT_NAME 谁都能在自己进程里设），祖先链给不了——执行者的进程树里
    必有它自己的客户端程序。判不出（链里一个客户端程序都没有、调用方不是执行者）同样返回 (False, 说明)：
    脱离了进程树的调用按拒。"""
    clients = [c for c in (ident.get("clients") or ()) if c in CLIENT_PROGRAMS]
    if not clients:
        return False, "祖先链里没有 ZCode 的客户端程序（" + "、".join(SELF_APPROVE_CLIENTS) + "），判不出是不是主控的进程"
    others = sorted(set(clients) - set(SELF_APPROVE_CLIENTS))
    if others:
        return False, "祖先链里有别的客户端程序 " + "、".join(others) + "：这个名字不是主控的进程给的"
    return True, ""


def _self_approve_allowed(rec, ident, flagged) -> tuple:
    """主控自批的判定表（任务 2612181207）：命令带 --self-approve 时，能不能越过「声明人不能批自己
    声明的批次」。要同时成立：批次带自批标记；命令带开关；调用方是执行者且在主控名单里；祖源是 ZCode 自己的进程
    （_self_approve_ancestry，任务 2612181208）；批次是它自己代执行者声明的；批次此刻有效。
    任何一条不成立返回 (False, 说明)，调用方按老规则拒。"""
    if not flagged:
        return False, "命令没带 --self-approve"
    if not rec.get("self_approve"):
        return False, "批次不带自批标记"
    if ident["kind"] != "executor" or ident["name"] not in BATCH_DECLARERS:
        return False, "调用方不在主控名单里"
    ok, why = _self_approve_ancestry(ident)
    if not ok:
        return False, why
    if rec.get("declared_by_kind") != "executor" or rec.get("declared_by") != ident["name"]:
        return False, "批次不是调用方自己代执行者声明的"
    if not batch_live(rec, _now()):
        return False, "批次已过期或不在可批准的状态"
    return True, ""


def _notify_self_approve(rec, ident, source) -> str:
    """主控自批做成之后往总线发一条事件（任务 2612181207）：批次号、执行者、任务号、授权来源——
    与执行者代批的事件（sensitive_approve_proxy）分得开。干跑开关为 1 不发；
    发不出去只回一句说明，不影响批准。"""
    if os.environ.get("NEXUS_SENSITIVE_DRYRUN") == "1":
        return "dryrun"
    detail = (f"主控自批：批次 {rec.get('batch_id')}，执行者 {rec.get('agent') or '?'}，"
              f"任务 {rec.get('task_ref') or '（没写）'}，主控 {ident['name']}；"
              f"授权来源：{_note_text(source) or '（没写）'}")
    return _post_batch_event("sensitive_batch_self_approve", detail, ident["name"])


def _post_batch_event(event_type, detail, agent) -> str:
    """整批批准类动作做成之后往总线发一条事件（主控自批、声明人批准共用一个出口）。干跑开关为 1 不发；
    发不出去只回一句说明，不影响批准。"""
    if os.environ.get("NEXUS_SENSITIVE_DRYRUN") == "1":
        return "dryrun"
    body = json.dumps({"agent": agent, "type": event_type, "detail": detail}, ensure_ascii=False).encode()
    try:
        req = urllib.request.Request(os.environ.get(EVENT_URL_ENV) or APPROVE_EVENT_URL, data=body,
                                     headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=3) as resp:
            return f"ok {resp.status}"
    except Exception as e:  # silent: 发不出去只回一句说明，批准结果不受影响  # noqa: BLE001 事件寄不出去不该让已做成的批准报错，异常类型名回给调用方
        return f"err {type(e).__name__}"


def _warn_self_approve(ref, applicant, ident, rec, source) -> None:
    """主控自批要显眼：标准错误打一行醒目提示，再往总线发一条事件。"""
    print(f"⚠️ 主控自批：{ref} 是你自己（{ident['name']}）给 {applicant or '（空）'} 代声明的批次，"
          f"现在由你自己批准（任务 {rec.get('task_ref') or '（没写）'}）；授权来源：{source}", file=sys.stderr)
    print("事件：" + _notify_self_approve(rec, ident, source), file=sys.stderr)


def _declarer_master_allowed(rec, ident) -> tuple:
    """代声明它的主控能不能自己批这个批次（任务 2612300139，用户 2026-12-30 23:43「全部修复」裁定、调研报告 G5；
    LOOP 2612300130 §2A）。从前「声明人不能批自己声明的批次」：主控给执行者代声明之后只能等别的执行者或用户来批，
    调研实弹里 5 次卡在这里。现在同时成立就放行：调用方是执行者且在主控名单里；祖源是 ZCode 自己的进程
    （名字可由环境变量给、祖先链给不了，口径同 _self_approve_ancestry——执行者冒一个主控的名字批不走）；
    批次是它自己代执行者声明的；批次的申请人不是它自己。不用 --self-approve 开关，也不受那个口子到期时刻的约束。
    执行者侧的制衡没动：申请人不能批自己的（_check_approver），不在主控名单里的名字走不进这条路口。
    批次过没过期不在这里判——过期由 batch_approve 报「已经过期，要重新声明」，别报成「声明人不能批」。"""
    if ident["kind"] != "executor" or ident["name"] not in BATCH_DECLARERS:
        return False, "调用方不在主控名单里"
    ok, why = _self_approve_ancestry(ident)
    if not ok:
        return False, why
    if rec.get("declared_by_kind") != "executor" or rec.get("declared_by") != ident["name"]:
        return False, "批次不是调用方自己代执行者声明的"
    if str(rec.get("agent") or "") == ident["name"]:
        return False, "批次的申请人就是调用方自己：不能批自己的"
    return True, ""


def _notify_declarer_approve(rec, ident, source) -> str:
    """声明人批准做成之后往总线发一条事件（任务 2612300139）：与执行者代批、主控自批（带标记那条）分得开。"""
    detail = (f"声明人批准：批次 {rec.get('batch_id')}，执行者 {rec.get('agent') or '?'}，"
              f"任务 {rec.get('task_ref') or '（没写）'}，主控 {ident['name']}；"
              f"授权来源：{_note_text(source) or '（没写）'}")
    return _post_batch_event("sensitive_batch_declarer_approve", detail, ident["name"])


def _warn_declarer_approve(ref, applicant, ident, rec, source) -> None:
    """声明人批准要显眼：标准错误打一行醒目提示，再往总线发一条事件。"""
    print(f"⚠️ 声明人批准：{ref} 是你自己（{ident['name']}）给 {applicant or '（空）'} 代声明的，"
          f"现在由你自己批准（任务 {rec.get('task_ref') or '（没写）'}）；依据：{ident['basis']}；授权来源：{source}",
          file=sys.stderr)
    print("事件：" + _notify_declarer_approve(rec, ident, source), file=sys.stderr)


def _cli_approve_batch(args) -> int:
    """approve --batch <批次号> --note 文字：整批批准。

    调用方校验与 `approve <申请号>` 是同一道门（任务 2612121025）：先认「谁在批」，再按判定表判。
    申请人是批次的声明者；同一个执行者、认不出名字、拿不准，都拒绝（退出码 APPROVE_DENIED_EXIT，什么都不改）；
    别的执行者代批允许，但记「执行者代批」、打醒目提示、发一条事件；真人允许并记下依据。
    备注必填、至少 BATCH_NOTE_MIN 个字，要写明授权来源（用户哪天的裁定、哪条会话）：
    授权面比单条大，留下能追的凭据。做成之后往总线广播一条。
    主控自批（任务 2612181207，用户 2026-12-20 授权）：声明时带了 --self-approve 的批次，代声明它的主控
    带同一个开关可以自己批准（判定表见 _self_approve_allowed）；做成后审计、总线事件、广播、醒目提示
    都记成「主控自批」，与执行者代批分得开。批次不带标记、命令没带开关、调用方不是代声明它的主控——
    照旧按「声明人不能批自己声明的批次」拒（什么都不改，审计仍记 self_approve_denied）。
    声明人可批（任务 2612300139）：不带开关的路多了一个路口——代声明它的主控、祖源是 ZCode 自己的进程，
    直接批准自己给执行者声明的批次（判定表见 _declarer_master_allowed）；做成后审计 declarer_approve、
    总线事件 sensitive_batch_declarer_approve、醒目提示，与执行者代批、主控自批都分得开。祖源不对的照旧拒。
    """
    batch_id = args[0] if args else ""
    if not batch_id:
        return _usage()
    note = _note_text(_flag_value(args, "--note"))
    if not batch_note_ok(note):
        print(f"没有批准：备注必填、至少 {BATCH_NOTE_MIN} 个字，要写明授权来源（用户哪天的裁定、哪条会话）；现在 {len(note)} 字")
        return 3
    applicant = (load_batches().get(batch_id) or {}).get("agent") or ""
    ident = _approver_identity()
    ok, why, how = _check_approver(applicant, ident)
    if not ok:
        _audit_approve("self_approve_denied", f"批次 {batch_id}", applicant, ident, reason=why)
        print(f"没有批准：{why}（批次 {batch_id}，申请人 {applicant or '（空）'}；批次与它名下的申请都没变）", file=sys.stderr)
        return APPROVE_DENIED_EXIT
    rec_b = load_batches().get(batch_id) or {}
    # 主控自批（任务 2612181207）：命令带开关、批次带标记、调用方在主控名单里、批次是它自己代执行者声明的、
    # 批次此刻有效——五件事同时成立才放行
    self_ok, not_allowed = _self_approve_allowed(rec_b, ident, "--self-approve" in args)
    declarer_ok, declarer_why = _declarer_master_allowed(rec_b, ident)     # 声明人可批（任务 2612300139）：不靠开关，靠祖源
    if rec_b.get("declared_by_kind") == "executor" and ident["kind"] == "executor" \
            and ident["name"] == rec_b.get("declared_by") and not self_ok and not declarer_ok:
        why = (f"调用方 {ident['name']} 声明了批次 {batch_id}（申请人 {applicant}）："
               "声明人不能批自己声明的批次")
        flagged = "--self-approve" in args
        if flagged:      # 带了开关还被拒（任务 2612181208）：没过的是哪一条、名字来路，写进拒绝理由，查台账的人不用再猜
            why += f"（{not_allowed}；名字来路 {ident.get('name_source') or '（无）'}）"
        else:           # 不带开关被拒（任务 2612300139）：多半是祖源不是 ZCode 自己的进程——写明是哪一条
            why += f"（声明人可批只认 ZCode 自己的进程：{declarer_why}）"
        _audit_approve("self_approve_denied", f"批次 {batch_id}", applicant, ident, reason=why,
                       name_source=ident.get("name_source") if flagged else None)
        print(f"没有批准：{why}（批次与它名下的申请都没变）", file=sys.stderr)
        return APPROVE_DENIED_EXIT
    actor, sender = (ident["name"], ident["name"]) if how == "executor-proxy" else (ident["user"], "")
    rec, err, done = batch_approve(batch_id, note=note, actor=actor)
    if err:
        print(err)
        return 3
    if self_ok:
        _audit_approve("self_declared_self_approve", f"批次 {batch_id}", applicant, ident, reason=note,
                       name_source=ident.get("name_source"))
    elif declarer_ok:
        _audit_approve("declarer_approve", f"批次 {batch_id}", applicant, ident, reason=note,
                       name_source=ident.get("name_source"))
    else:
        _audit_approve("executor_proxy_approve" if how == "executor-proxy" else "approver_basis",
                        f"批次 {batch_id}", applicant, ident)
    print(f"{batch_id} -> approved（逐条批准了 {len(done)} 条待批申请）")
    if self_ok:
        _warn_self_approve(f"批次 {batch_id}", applicant, ident, rec, note)
    elif declarer_ok:
        _warn_declarer_approve(f"批次 {batch_id}", applicant, ident, rec, note)
    elif how == "executor-proxy":
        _warn_proxy(f"批次 {batch_id}", applicant, ident)
    print("广播：" + broadcast_batch("approve", rec, actor, note, sender=sender), file=sys.stderr)
    return 0


# ---------------- 命令行 ----------------

_KIND_CN = {"human": "真人", "executor": "执行者", "unknown": "判不出"}


def _cli_whoami() -> int:
    """只读：打印调用方的类别、名字（只有执行者才有）、系统用户名、依据。什么都不写（任务 2612130227）。

    给真人在自己的终端里核对用：跑出来是「真人」，批准命令才会被接受。"""
    ident = _approver_identity()
    kind = str(ident.get("kind") or "unknown")
    print(f"类别: {_KIND_CN.get(kind, kind)}（{kind}）")
    print(f"名字: {ident.get('name') or '（只有执行者才有）'}")
    print(f"系统用户名: {ident.get('user') or ''}")
    print(f"依据: {ident.get('basis') or ''}")
    return 0


def allow_max_hours(cfg=None) -> float:
    """授权条目时长的上限（小时）：配置 allow_max_hours；没配（或配得不合规矩）就与批次的上限相同。"""
    cfg = cfg if cfg is not None else load_config()
    value = cfg.get("allow_max_hours")
    if isinstance(value, (int, float)) and not isinstance(value, bool) and value > 0:
        return float(value)
    return batch_limits(cfg)[1]


def _cli_allow_add(args) -> int:
    """allow add --path 通配 --hours N --reason 文字：只有真人能加（任务 2612130227）。

    名单条目对所有身份生效——谁都能加，就等于谁都能给自己放行。所以调用方判成执行者、或判不出，都不加：
    退出码 5、台账追加一行审计（allow_add_denied）、标准错误一句说明。时长超过上限（allow_max_hours）也不加。
    加成的条目记创建人（登录名）与依据。判定用的是批准命令那一套（_approver_identity）。"""
    pattern = hours = reason = ""
    for flag, name in (("--path", "pattern"), ("--hours", "hours"), ("--reason", "reason")):
        if flag in args:
            i = args.index(flag)
            val = args[i + 1] if i + 1 < len(args) else ""
            if name == "pattern":
                pattern = val
            elif name == "hours":
                hours = val
            else:
                reason = val
    if not pattern or not hours:
        return _usage()
    # 命令行参数是系统按字节给的，不合法字节会被解成孤立代理项：入口先规范化，
    # 免得写回授权名单时抛 UnicodeEncodeError（任务 2612132156）。
    pattern, reason = safe_text(pattern), safe_text(reason)
    ident = _approver_identity()
    why, value = "", 0.0
    if ident["kind"] != "human":
        if ident["kind"] == "executor":
            who = "执行者" + (f" {ident['name']}" if ident.get("name") else "（认不出名字）")
        else:
            who = "判不出是真人还是执行者的调用方"
        why = f"授权名单只许真人加，调用方是{who}：没有加"
    else:
        try:
            limit = allow_max_hours()
            value = float(hours)
        except ValueError:
            why = f"时长 {hours} 看不懂（要写小时数）：没有加"
        else:
            if not value > 0 or value > limit:
                why = f"时长 {hours} 小时不合规矩（要大于 0、不超过上限 {limit:g} 小时）：没有加"
    if why:
        _audit_approve("allow_add_denied", f"allow add {pattern}", "", ident, reason=why)
        print(why, file=sys.stderr)
        return ALLOW_DENIED_EXIT
    entry = {"id": "ALW-" + secrets.token_hex(4), "pattern": pattern,
             "expires_at": (datetime.now(timezone.utc) + timedelta(hours=value)).isoformat(timespec="seconds"),
             "reason": reason, "created_at": now_iso(),
             "created_by": ident.get("user") or "", "created_by_kind": "human",
             "basis": str(ident.get("basis") or "")[:200]}
    entries = load_allow()
    entries.append(entry)
    _save_allow(entries)
    print(safe_text(json.dumps(entry, ensure_ascii=False)))
    return 0


def _cli_preauth_lint(args) -> int:
    """逐行列出预授权行：认得了写明盖什么，认不了写原因。给了 LOOP.md 路径只看那一份；不给就看所有在跑的 LOOP。
    只读，不改任何东西。全部认得退出 0；有认不了、或主机行的规则一条都盖不住的，退出 1。"""
    cfg = load_config()
    if args:
        try:
            text = Path(args[0]).expanduser().read_text(encoding="utf-8", errors="replace")
        except OSError as e:
            print(f"读不了 {args[0]}：{type(e).__name__}", file=sys.stderr)
            return 3
        fm = _loop_frontmatter(text)
        rows = [{"loop_id": fm.get("loop_id") or Path(args[0]).parent.name.split("-")[0], "file": args[0],
                 "line_no": no, "text": line} for no, line in _section_2a_lines(text) if PREAUTH_TOKEN in line]
        if fm.get("status") != "running":
            print(f"注意：这份 LOOP 的 status 是「{fm.get('status') or '没写'}」，不是 running——守卫只读在跑的 LOOP，下面只是核对写法")
    else:
        rows = load_running_loop_auths()
        if not rows:
            print("没有在跑的 LOOP 带「预授权:」行")
            return 0
    bad = 0
    for a in rows:
        where = f"LOOP {a.get('loop_id')}  {a.get('file')}:{a.get('line_no')}"
        why = []
        p = parse_preauth(a.get("text", ""), cfg=cfg, why=why)
        if not p:
            body = re.split(r"\|", str(a.get("text", "")).split(PREAUTH_TOKEN, 1)[-1])[0].strip()
            print(f"✗ {where}\n    {body[:200]}\n    守卫认不了：{why[0] if why else '语法不合'}")
            bad += 1
            continue
        covers = [r for r in p["rules"] if r in PREAUTH_HOST_RULES]
        mark, note = "✓", ""
        if p["kind"] == "host":
            if covers:
                note = "主机= 命令实际连到这些主机就算，只盖远端那一段；盖得住的规则：" + "、".join(covers)
            else:
                mark, note = "✗", "这一行列的规则主机行一条都盖不住（钱与凭据类请写 命令=<通配>，或逐条批）"
        elif p["kind"] == "cmd":
            note = "命令= 整条命令按通配比"
        elif any(ch in p["target"] for ch in "*?["):
            note = "目标= 带通配：只盖写文件，盖不住命令（部署 / 上传请改写 主机=<ip>，按形状认请写 命令=<通配>）"
        elif PREAUTH_HOST_RE.fullmatch(p["target"]):
            note = "目标= 是一个主机名 / IP，现在按字面比（命令里出现这几个字就算）；要按「实际连到这台主机」认请改写 主机="
        else:
            note = "目标= 写文件按通配、命令按字面比"
        print(f"{mark} {where}\n    {p['raw'][:200]}\n    窗口到 {p['until']:%m-%d %H:%M}"
              + (f"，执行者 {','.join(p['executors'])}" if p["executors"] else "") + f"；{note}")
        if mark == "✗":
            bad += 1
    return 1 if bad else 0


def _cli_preauth_test(args) -> int:
    """预演一条命令或一次写文件：会命中哪条规则、会不会按 §2A 预授权放行；不放行的话是哪一行、为什么。只读。
    退出码：0 = 不会被拦（不命中 / 只留痕 / 预授权放行），1 = 照旧拦下出申请，2 = 参数不对。"""
    command = path = agent = ""
    i = 0
    while i < len(args):
        if args[i] in ("--command", "--path", "--agent") and i + 1 < len(args):
            if args[i] == "--command":
                command = args[i + 1]
            elif args[i] == "--path":
                path = args[i + 1]
            else:
                agent = args[i + 1]
            i += 2
            continue
        return _usage()
    if not command and not path:
        return _usage()
    cfg = load_config()
    command, path = safe_text(command), safe_text(path)
    rid, action, note = classify_ex(command=command, path=path, cfg=cfg)
    if not rid:
        print("不命中任何规则")
        return 0
    print(f"规则={rid}  动作={action}" + (f"（{note}）" if note else ""))
    if action != "ask":
        return 0 if action == "log" else 1
    why = []
    hits = preauth_matches(rid, path=path, command=command, agent=agent or _cli_identity()[0], cfg=cfg, explain=why)
    if hits:
        print(f"按 §2A 预授权放行（LOOP {hits[0]['loop_id']} 行 {hits[0]['line_no']}）")
        return 0
    print("照旧拦下、出申请。" + ("预授权没盖住这一条的原因：" if why else "没有在跑的 LOOP 带预授权行。"))
    # 还有效的行先列（任务 2612300128）：窗口已过的旧行排在前面会把真正的原因挤出前六条；过期的只报行数
    live = [w for w in why if "窗口已过" not in w]
    expired = len(why) - len(live)
    for line in live[:6] + ([f"（另有 {expired} 行窗口已过，略）"] if expired else []):
        print("  · " + line)
    return 1


EXPIRE_DENIED_EXIT = 4     # expire 做不成（不是 pending、--from 对不上），以及已作废的申请不能再批准或拒绝


def _cli_expire(args) -> int:
    """expire REQ --note 文字 [--from 名]：把一条 pending 申请作废为 expired（任务 2612181211）。

    给积压的、没人会再批的申请收口用。作废走 set_status 同一条路（台账追加一行，带备注与操作人），备注必填——销账要带归因；
    --from 给了名，只作废那个名下的申请。它既不是拒绝（同指纹的新申请照发得出来，不进 rejected_recent），也不是批准
    （不放行任何东西，不进 reusable_approval）；并且是终态：之后 approve / reject 都做不成，wait 见到它就退出。
    """
    if not args or args[0].startswith("-"):
        return _usage()
    req_id = safe_text(args[0]).strip()
    note = safe_text(_flag_value(args, "--note")).strip()
    only = safe_text(_flag_value(args, "--from")).strip()
    if not note:
        print("没有作废：expire 要带 --note 写明理由（销账要带归因）", file=sys.stderr)
        return _usage()
    rec = load_requests().get(req_id)
    if not rec:
        print(f"不存在: {req_id}")
        return 3
    if only and (rec.get("agent") or "") != only:
        print(f"没有作废：申请 {req_id} 的申请人不是 {only}", file=sys.stderr)
        return EXPIRE_DENIED_EXIT
    if rec.get("status") != "pending":
        print(f"没有作废：申请 {req_id} 现在是 {rec.get('status')}，只有 pending 可以 expire", file=sys.stderr)
        return EXPIRE_DENIED_EXIT
    caller, source = _cli_identity()
    actor, _signed = _cli_actor(caller, source)
    set_status(req_id, "expired", note=note, actor=actor)
    print(f"{req_id} -> expired（{note}）")
    return 0


def _usage() -> int:
    print("用法: sensitive-ops.sh {list|status REQ|approve REQ [--note 文字]|reject REQ [--note 文字]|"
          "expire REQ --note 文字(必填，写明作废理由) [--from 名]|"
          "wait REQ [--timeout 秒]|whoami|allow add --path 通配 --hours N(不超过上限) --reason 文字(只有真人能加)|"
          "allow list|allow revoke 编号|"
          "batch begin 批次号 --hours N --paths 通配,… --reason 文字(至少二十个字，写明授权来源)|batch list|batch revoke 批次号 [--note 文字]|"
          "approve --batch 批次号 --note 文字(必填，至少二十个字，写明授权来源)|check \"命令\"|"
          "preauth lint [LOOP.md]|preauth test (--command 命令 | --path 路径) [--agent 名]|"
          "preauth exempt LOOP编号 --note 文字(必填，至少二十个字，写用户原话与时间)}\n"
          "主控给执行者声明批次：batch begin 批次号 --agent 执行者名 --task 任务号 --hours N --paths 通配,… --reason 文字"
          "（只有主控能代声明）\n"
          "主控自批（任务 2612181207，用户 2026-12-20 授权）：上面的代声明命令再加 --self-approve；"
          "批准时 approve --batch 批次号 --self-approve --note 文字(至少二十个字，写明授权来源)。"
          "三句边界：只限 NEXUS 系统文件（永不走批次的那几类规则与守卫自己的文件照旧逐条问）；"
          f"批次不超过 {SELF_APPROVE_HOURS_MAX:g} 小时；口子到期日 {SELF_APPROVE_UNTIL[:10]}，"
          "到期回到由用户或别的执行者批。"
          "自批只认主控自己的进程：祖先链里的客户端程序只能是 zcode-cli，执行者的进程带开关声明、带开关批准都被拒；"
          "脱离了进程树的调用（祖先是 launchd 这类，判不出）同样按拒。"
          "声明人可批（任务 2612300139，用户 2026-12-30 23:43「全部修复」裁定）：代声明它的主控不用开关也能直接"
          "approve --batch 批次号 --note 文字 批准自己给执行者声明的批次——同样只认 zcode-cli 自己的进程；"
          "执行者不能批自己名下的东西这道门没动。"
          "干跑开关（NEXUS_SENSITIVE_DRYRUN=1）只拦外发（广播、总线事件），不拦落账："
          "在真实台账上干跑一遍自批，会留下真批次与真批准——要试就用 NEXUS_SENSITIVE_BATCH_FILE 与 "
          "NEXUS_SENSITIVE_REQUESTS_FILE 把状态文件指到临时目录。")
    return 2


def main(argv) -> int:
    if not argv:
        return _usage()
    action, rest = argv[0], argv[1:]
    if action == "whoami":
        return _cli_whoami()
    if action == "list":
        pend = [r for r in load_requests().values() if r.get("status") == "pending"]
        for r in sorted(pend, key=lambda x: str(x.get("at"))):
            # 2612111840：申请带批次号时多显示一项
            # 2612181169：命令先打码再截断——先截断会把口令截剩前半截
            print(f"{r['req_id']}  {r.get('at','')}  {r.get('agent','')}  {r.get('rule','')}  {mask_plaintext(str(r.get('command') or r.get('path') or ''))[:60]}"
                  + (f"  批次 {r['batch_id']}" if r.get("batch_id") else ""))
        if not pend:
            print("（没有 pending 申请）")
        return 0
    if action == "expire":         # 2612181211：把一条 pending 申请作废
        return _cli_expire(rest)
    if action == "claim":          # 2612281021：认领一条待批申请（先到先得；代管离线原主控的单）
        return _cli_claim(rest)
    if action == "queue":          # 2612181233 G 组：审批队列全景 / queue tick / queue route REQ（真实现 approval_router.py）
        import nexusos_xdr.approval_router as _ar
        sub = rest[0] if rest else "status"
        if sub == "tick":
            print(json.dumps(_ar.tick(), ensure_ascii=False))
            return 0
        if sub == "route" and len(rest) > 1:
            print(json.dumps(_ar.route(rest[1]), ensure_ascii=False))
            return 0
        if sub == "status" or sub.startswith("-"):
            pass
        _st = _ar.status()
        print("审批队列（按状态计数）:", json.dumps(_st["by_state"], ensure_ascii=False))
        if not _st["open"]:
            print("（队列里没有未决申请）")
        for it in _st["open"]:
            print(f"{it['req_id']}  {it['state']:<11} {str(it['rule']):<16} {str(it['agent']):<8} → {it['target']}  "
                  f"已等 {it['age_s']}s  尝试 {it['attempts']}  {it['object']}")
        return 0
    if action in ("status", "approve", "reject", "wait"):
        if not rest:
            return _usage()
        if action == "approve" and rest and rest[0] == "--batch":
            return _cli_approve_batch(rest[1:])
        req_id = rest[0]
        note = ""
        if "--note" in rest:
            i = rest.index("--note")
            note = rest[i + 1] if i + 1 < len(rest) else ""
        rec = load_requests().get(req_id)
        if action == "status":
            if not rec:
                print(f"不存在: {req_id}")
                return 3
            print(f"{req_id}  status={rec.get('status')}  rule={rec.get('rule')}  agent={rec.get('agent')}  at={rec.get('at')}")
            return 0
        if action in ("approve", "reject"):
            if not rec:
                print(f"不存在: {req_id}")
                return 3
            if rec.get("status") == "expired":     # 2612181211：作废是终态——拒一下它就进了拒门、批一下它就能放行；要放行就重新发起
                print(f"没有改成：申请 {req_id} 已作废（expired），不能再批准或拒绝；确有需要就重新发起，会生成新的申请编号",
                      file=sys.stderr)
                return EXPIRE_DENIED_EXIT
            actor, how, ident = "", "", None
            if action == "approve":
                # 2612121025：先认「谁在批」，再按判定表判（与 approve --batch 同一道门）；拒绝时什么都不改。
                ident = _approver_identity()
                ok, why, how = _check_approver(rec.get("agent"), ident)
                if not ok:
                    _audit_approve("self_approve_denied", req_id, rec.get("agent"), ident, reason=why)
                    print(f"没有批准：{why}（申请 {req_id}，申请人 {rec.get('agent')}；状态没变）", file=sys.stderr)
                    return APPROVE_DENIED_EXIT
                if how == "executor-proxy":
                    actor = ident["name"]
                _audit_approve("executor_proxy_approve" if how == "executor-proxy" else "approver_basis",
                               req_id, rec.get("agent"), ident)
            set_status(req_id, "approved" if action == "approve" else "rejected", note=note, actor=actor)
            print(f"{req_id} -> {'approved' if action == 'approve' else 'rejected'}")
            if how == "executor-proxy":
                _warn_proxy(req_id, rec.get("agent"), ident)
            return 0
        # wait：每秒查一次
        timeout = 60
        if "--timeout" in rest:
            i = rest.index("--timeout")
            timeout = int(rest[i + 1]) if i + 1 < len(rest) else 60
        if not rec:
            print(f"不存在: {req_id}")
            return 3
        for _ in range(max(1, timeout)):
            cur = load_requests().get(req_id, {}).get("status")
            if cur == "approved":
                print(f"{req_id} approved")
                return 0
            if cur == "rejected":
                print(f"{req_id} rejected")
                return 4
            if cur == "expired":       # 2612181211：等的那条被作废了，不再干等到超时
                print(f"{req_id} expired")
                return 4
            time.sleep(1)
        print(f"{req_id} 超时（{timeout}s 内未见决定，仍为 {load_requests().get(req_id, {}).get('status')}）")
        return 5
    if action == "batch":
        if not rest:
            return _usage()
        sub, args = rest[0], rest[1:]
        if sub == "begin":
            return _cli_batch_begin(args)
        if sub == "list":
            return _cli_batch_list()
        if sub == "revoke":
            return _cli_batch_revoke(args)
        return _usage()
    if action == "allow":
        if not rest:
            return _usage()
        sub = rest[0]
        if sub == "add":
            return _cli_allow_add(rest[1:])
        if sub == "list":
            for e in load_allow():
                flag = "revoked" if e.get("revoked") else ("expired" if _epoch(e.get("expires_at")) <= time.time() else "active")
                print(f"{e.get('id')}  {flag}  到期 {e.get('expires_at')}  {e.get('pattern')}  {e.get('reason','')}"
                      f"  创建人 {e.get('created_by') or '（没记）'}")
            return 0
        if sub == "revoke":
            if len(rest) < 2:
                return _usage()
            entries = load_allow()
            keep = [e for e in entries if e.get("id") != rest[1]]
            if len(keep) == len(entries):
                print(f"不存在: {rest[1]}")
                return 3
            _save_allow(keep)
            print(f"{rest[1]} 已撤销")
            return 0
        return _usage()
    if action == "check":
        if not rest:
            return _usage()
        target = " ".join(rest)
        rid, act = classify(command=target)
        print(f"{rid or '（不命中）'}  action={act or 'none'}")
        return 0
    if action == "preauth":        # 2612160853：预授权行的核对与预演（只读）
        if not rest:
            return _usage()
        sub, args = rest[0], rest[1:]
        if sub == "lint":
            return _cli_preauth_lint(args)
        if sub == "test":
            return _cli_preauth_test(args)
        if sub == "exempt":        # 2612181172：登记一次宵禁豁免（只管一个 LOOP、只管一次宵禁窗口）
            return _cli_preauth_exempt(args)
        return _usage()
    return _usage()


def masked_stdout():
    """命令行出口用的打印函数（任务 2612181169）：打到标准输出、标准错误的文本里有明文口令就换成占位。"""
    _print = print

    def _masked(*args, **kwargs):
        _print(*(mask_plaintext(a) if isinstance(a, str) else a for a in args), **kwargs)

    return _masked


if __name__ == "__main__":
    # 2612181169：命令行直跑时出口统一打码——哪个子命令回显什么，明文口令都不出现在输出里。
    # 只在直接运行命令行时生效（钩子以模块方式导入，不经过这里）。
    print = masked_stdout()  # noqa: A001
    sys.exit(main(sys.argv[1:]))
