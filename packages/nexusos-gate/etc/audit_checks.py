#!/usr/bin/env python3
"""audit_checks.py — Task816 审计 gate 自研检查（ruff 覆盖不了的语义层）

子命令：
  observability <project_root>   C15：staged diff 里新增 except 块必须有 log
                                 （logger.warning/error/exception/critical/info）或
                                 显式 `# silent: 理由` 声明；仅 logger.debug=吞错命中；
                                 裸 return/continue/break 出 except 块无 log 也命中
  contract <project_root>        C16：diff 触及 Redis 键读写/API 路由 → 提醒跨端契约
                                 须附写读双方对齐证据（自动判不了语义，强制提醒降级）
  comment <project_root>         C18：新增 def/class 无 docstring、新增纯 ASCII 注释、
                                 连续三行以上像代码的注释

差异从哪来（任务 2612121432 起，取差异与判差异分开）：
  audit_checks.py <子命令> <project_root>
      原调法，门禁配置（code.yaml 的 C15、C16、C18）就是这么调的：读暂存区对最新提交的差异。
  audit_checks.py <子命令> <project_root> --diff-file <差异文件>
      对着一份现成的差异文本判（验收时拿历史提交的差异跑就用它）。文件按字节读，不依赖暂存区。
  audit_checks.py <子命令> <project_root> --diff-range <提交区间> [--path <模式> ...]
      按提交区间取差异（例：0e145f3f1^..0e145f3f1）；--path 可重复给，通配按 glob。
      不给 --path 时与原调法同一个取法（observability 与 comment 只要 *.py；contract 所有文件）；
      给了 --path 就按给的模式取，要只看 .py 就把模式写到 .py 为止。
  自己取差异喂给 --diff-file 时，取法要跟子命令对上：observability 与 comment 带上下文 8 行，contract 不带上下文。

解码：差异按字节取，先按 UTF-8 严格解码；解不了才宽松解码（解不了的字节按替代字符 U+FFFD 处理，判定照常做），
并在结论行之前印一行提示：真正解不了的字节几处、在哪些文件（被删掉的文件按它旧文件侧的头认）。
能严格解码的差异不印提示——差异正文里本来就有的替代字符是合法序列，不算解不了的字节。能解码的差异，结论与从前逐字相同。
取差异那一步 git 自己失败了：印一行取差异失败与 git 的报错，退出码 2（从前是当成没有差异、印「通过」）。

给用例的入口：judge_observability(diff)、judge_contract(diff)、judge_comment(diff, root) 对着一份差异文本判并
返回退出码；decode_diff(raw) 把差异的字节解码，返回 (文本, [(文件, 解不了的字节数)])——能严格解码时清单为空；
run(...) 是命令行用的那一层。

设计原则（README 诚实边界同款）：不求完美求有。grep 级启发式，误报可 WARN 容忍
（C14-C16 全部 WARN 起步，跑稳 2 轮再评估升 REJECT）。
"""
import argparse
import os
import re
import subprocess
import sys

LOG_RE = re.compile(r"logger\.(warning|error|exception|critical|info)\(")
DEBUG_RE = re.compile(r"logger\.debug\(")
SILENT_RE = re.compile(r"#\s*silent:")
EXCEPT_RE = re.compile(r"^\+\s*(except\b|}\s*catch)")   # py 为主，顺手覆盖 js 形态
ADDED_RE = re.compile(r"^\+")
HUNK_RE = re.compile(r"^@@")

CONTRACT_RE = re.compile(
    r"(_r_set|_r_get|\.setex\(|SMEMBERS|@router\.|include_router|ws_channel_|"
    r"latest_positions|qmt765:|publish\()"
)

CONTEXT = 8      # observability 与 comment 看上下文 8 行、只要 *.py；contract 不带上下文、所有文件

# 一段合法的 UTF-8 序列：ASCII、两字节、三字节（不许过长、不许落进代理区）、四字节（不许超过 U+10FFFF）
_UTF8_SEQUENCE = re.compile(
    rb"[\x00-\x7f]|[\xc2-\xdf][\x80-\xbf]|\xe0[\xa0-\xbf][\x80-\xbf]|[\xe1-\xec][\x80-\xbf]{2}"
    rb"|\xed[\x80-\x9f][\x80-\xbf]|[\xee-\xef][\x80-\xbf]{2}|\xf0[\x90-\xbf][\x80-\xbf]{2}"
    rb"|[\xf1-\xf3][\x80-\xbf]{2}|\xf4[\x80-\x8f][\x80-\xbf]{2}")


# ── 取差异 ────────────────────────────────────────────────────────────────────

def _git(args, cwd):
    """起一次 git，返回它的标准输出（字节，不解码）。git 自己失败时带着它的标准错误抛出来。"""
    # Task1552 S2：quotepath=off——中文路径八进制转义致 grep '\.py$' 漏检（1545 实证）
    done = subprocess.run(["git", "-c", "core.quotepath=off", *args], cwd=cwd, capture_output=True)
    if done.returncode != 0:
        raise RuntimeError(done.stderr.decode("utf-8", errors="replace").strip() or "git 返回 %d" % done.returncode)
    return done.stdout


def _diff_args(sub, selector, paths):
    """这个子命令取差异的 git 参数：选项在前、`--` 与路径在后。
    contract 不带上下文、所有文件；另外两个带上下文 8 行、不给 paths 时只要 *.py；给了 paths 就按给的模式取。"""
    args = ["diff", *selector]
    args += ["-U0"] if sub == "contract" else ["-U%d" % CONTEXT]
    if paths:
        args += ["--"] + [":(glob)" + p for p in paths]
    elif sub != "contract":
        args += ["--", "*.py"]
    return args


def get_staged_diff(root, sub):
    """暂存区对最新提交的差异（原调法），返回字节。"""
    return _git(_diff_args(sub, ["--cached"], []), root)


def get_range_diff(root, sub, rev_range, paths):
    """两个提交之间的差异，返回字节。paths 限定文件（通配按 glob）；给了就不再自动只要 *.py。"""
    return _git(_diff_args(sub, [rev_range], paths), root)


def _undecodable(line):
    """这一行字节里真正解不了的有几处：把合法的 UTF-8 序列去掉，剩下几个字节就是几处。正文自带的替代字符是合法序列，不算。"""
    return len(_UTF8_SEQUENCE.sub(b"", line))


def decode_diff(raw):
    """差异的字节先按 UTF-8 严格解码；解不了才宽松解码，并数出真正解不了的字节。

    返回 (文本, [(文件, 解不了的字节数)])。能严格解码时清单为空——差异正文里有没有替代字符都一样。
    解不了的字节按文件计，认差异里的两种文件头：新文件侧的头（+++ b/名字）；被删掉的文件只有旧文件侧的头
    （--- a/名字，后面跟 +++ /dev/null），按旧文件侧的头认。
    """
    try:
        return raw.decode("utf-8"), []
    except UnicodeDecodeError:
        pass  # silent: 解不了才往下走宽松解码并计数；能严格解码就没有解不了的字节
    per_file = {}
    cur = pending = ""
    for line in raw.split(b"\n"):
        name = cur
        if line.startswith(b"--- a/"):
            pending = line[6:].decode("utf-8", errors="replace")
            name = pending
        elif line.startswith(b"+++ b/"):
            cur, pending = line[6:].decode("utf-8", errors="replace"), ""
            name = cur
        elif line.startswith(b"+++ /dev/null"):
            cur, name = pending, pending      # 被删掉的文件：差异里只有旧文件侧的头
        n = _undecodable(line)
        if n:
            key = name or "（差异头部）"
            per_file[key] = per_file.get(key, 0) + n
    return raw.decode("utf-8", errors="replace"), sorted(per_file.items())


# ── 判差异（对着一份差异文本；不依赖暂存区）────────────────────────────────────

def judge_observability(diff, root=""):
    """C15 except 块可观测性：对着一份差异文本判。返回命中与否（0=通过）。"""
    hits = []
    in_block = False
    block: list = []
    block_file = ""
    cur_file = ""

    def flush():
        """结算当前 except 块：块里既没有日志调用也没有静默声明就记一次命中。"""
        if not in_block or not block:
            return
        body = "\n".join(block)
        if LOG_RE.search(body) or SILENT_RE.search(body):
            return
        kind = "debug 级吞错" if DEBUG_RE.search(body) else "except 块无日志"
        first = block[0].strip()[:80]
        hits.append(f"{block_file}: {kind}: {first}")

    for line in diff.splitlines():
        if line.startswith("+++ b/"):
            cur_file = line[6:]
        if EXCEPT_RE.match(line):
            flush()
            in_block = True
            block = [line[1:]]
            block_file = cur_file
            continue
        if in_block:
            if HUNK_RE.match(line) or line.startswith("+++ "):
                flush()
                in_block = False
                block = []
            elif ADDED_RE.match(line):
                block.append(line[1:])
                # except 块最多看 8 行新增（超了算块外）
                if len(block) > 8:
                    flush()
                    in_block = False
                    block = []
            elif line.startswith("-"):
                continue
            else:
                # 上下文行（未改动）也算块内证据——既有 log 调用在上下文里同样有效
                block.append(line)
                if len(block) > 8:
                    flush()
                    in_block = False
                    block = []
    flush()

    for h in hits:
        print(f"⚠️ {h}")
    if hits:
        print(f"C15 命中 {len(hits)} 处（except 块必须有 logger.warning/error/exception 或 `# silent: 理由` 声明）")
        return 1
    print("C15 可观测性检查通过（staged 新增 except 块均有日志/静默声明）")
    return 0


def judge_contract(diff, root=""):
    """C16 跨端契约改动提醒：对着一份差异文本判。命中即 WARN（强制提醒，不判语义）。"""
    added = [l for l in diff.splitlines() if ADDED_RE.match(l) and not l.startswith("+++")]
    hits = sorted({m.group(0) for l in added for m in [CONTRACT_RE.search(l)] if m})
    if hits:
        print(f"⚠️ 跨端契约改动（命中：{'、'.join(hits[:6])}）——任务书须附写读双方对齐证据"
              "（今晚 12 断链全是这类：键格式/TTL/枚举/字段名四模式）")
        return 1
    print("C16 无跨端契约改动信号")
    return 0


def judge_comment(diff, root):
    """C18 注释审计（§7.7 三查）：①diff 触及 def/class 无 docstring（ast 工作区法，删文件跳过）
    ②新增 # 注释纯 ASCII 疑似英文模板 ③连续≥3 行 # 呈代码特征=注释掉的代码。WARN 非禁止。"""
    import ast
    hits, defs, zh_missing, run = [], [], {}, []
    cur = ""
    CODEISH = re.compile(r"[=(]|import |return |:$")  # 代码特征: 赋值/调用/import/return/行尾:
    # 排除: shebang / linter 指令(noqa|type:|pylint 等) / URL / 空注释
    SKIP = re.compile(r"^\s*#!|^\s*#\s*(noqa|type:|pylint|mypy|ruff|fmt:|isort:)|https?://|^\s*#\s*$")

    def flush():
        """结算当前注释连跑段：≥3 行且代码特征≥2 → 记一次疑似残渣块。"""
        if len(run) >= 3 and sum(bool(CODEISH.search(c)) for _, c in run) >= 2:
            hits.append(f"{run[0][0]}: 疑似注释掉的代码块（连续 {len(run)} 行含赋值/调用特征——§7.7 残渣清理）")
    lineno = 0
    for i, line in enumerate(diff.splitlines()):
        if line.startswith("+++ b/"):
            cur, _ = line[6:], flush()
            run = []
            continue
        if HUNK_RE.match(line):
            flush(); run = []
            # 新文件侧起点-1。单行的小段 git 不写「,1」（例：@@ -0,0 +1 @@）——按正则取起点，
            # 别把「1 @@」整个拿去转整数（任务 2612121432：从前在这种表头上会崩）
            _head = re.match(r"^@@ -\d+(?:,\d+)? \+(\d+)", line)
            if _head:
                lineno = int(_head.group(1)) - 1
            continue
        lineno += 1 if line.startswith("+") and not line.startswith("+++") else 0
        m = re.match(r"^\+\s*(?:async\s+)?(?:def|class)\s+(\w+)", line)
        if m:
            # ast 工作区法+行号对齐：按名匹配会撞同名函数（自审实证 C15 老 flush）——
            # 记录 def 行号，ast 节点 lineno 对齐 ±2 内才认（async/装饰器容差）
            defs.append((cur, m.group(1), lineno, line[1:].strip()[:60]))
        cm = re.match(r"^\+\s*#(.*)$", line)
        if cm:
            run.append((cur, cm.group(1)))
            if not SKIP.search(line[1:]) and not re.search(r"[\u4e00-\u9fff]", cm.group(1)):
                zh_missing[cur] = zh_missing.get(cur, 0) + 1
        else:
            flush(); run = []
    flush()
    seen, uniq = set(), []
    for d in defs:
        if d[:2] not in seen:
            seen.add(d[:2]); uniq.append(d)
    for f, name, dline, src in uniq:
        try:
            with open(os.path.join(root, f), encoding="utf-8", errors="replace") as handle:
                tree = ast.parse(handle.read())
        except (OSError, SyntaxError):
            continue  # silent: 文件已删除或语法解析不了——这一处跳过，diff 自有别的门禁项兜
        for n in ast.walk(tree):
            if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) \
                    and n.name == name and abs(n.lineno - dline) <= 2 \
                    and not ast.get_docstring(n):
                hits.append(f"{f}:{dline} {src} … 无 docstring（§7.7）")
    for f, n in sorted(zh_missing.items()):
        hits.append(f"{f}: 新增纯 ASCII 注释 {n} 行（疑似英文模板——§7.7 注释用中文白话）")
    for h in hits:
        print(f"⚠️ {h}")
    if hits:
        print(f"C18 命中 {len(hits)} 处（注释审计 WARN：docstring/中文白话/残渣三查）")
        return 1
    print("C18 注释审计通过（新增面三查全过）")
    return 0


# ── 命令行用的那一层：取差异 → 解码 → 真有解不了的字节才印提示 → 判 ──────────────

def report_replaced(per_file):
    """差异里真有解不了的字节时，在结论行之前印一行提示（几处、在哪些文件）。"""
    if per_file:
        total = sum(n for _f, n in per_file)
        print(f"ℹ️ 差异里有 {total} 处解不了的字节（按替代字符计，判定照常做）：" + "、".join(f"{f}（{n}）" for f, n in per_file))


def run(sub, root, diff_file="", rev_range="", paths=None):
    """取差异（三选一：暂存区、差异文件、提交区间）→ 解码 → 真有解不了的字节先印提示 → 判。返回退出码。"""
    try:
        if diff_file:
            with open(diff_file, "rb") as handle:
                raw = handle.read()
        elif rev_range:
            raw = get_range_diff(root, sub, rev_range, paths or [])
        else:
            raw = get_staged_diff(root, sub)
    except (OSError, RuntimeError) as exc:
        print(f"取差异失败：{exc}")  # silent: 取不到差异不是吞错——印一行说明、返回 2 给门禁看
        return 2
    text, per_file = decode_diff(raw)
    report_replaced(per_file)
    return {"observability": judge_observability, "contract": judge_contract, "comment": judge_comment}[sub](text, root)


def observability(root):
    """原调法（留给按名字调它的旧代码）：读暂存区的差异判 C15。"""
    return run("observability", root)


def contract(root):
    """原调法：读暂存区的差异判 C16。"""
    return run("contract", root)


def comment_audit(root):
    """原调法：读暂存区的差异判 C18。"""
    return run("comment", root)


def main(argv=None):
    """命令行入口：原调法两个位置参数照旧；另有两个可选的差异来源与路径限定。"""
    parser = argparse.ArgumentParser(description="audit_checks.py——门禁自研的三项语义检查（详见文件头的说明）")
    parser.add_argument("subcommand", choices=("observability", "contract", "comment"))
    parser.add_argument("project_root")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--diff-file", default="", help="对着一份现成的差异文本判（按字节读）")
    source.add_argument("--diff-range", default="", help="按提交区间取差异，例 0e145f3f1^..0e145f3f1")
    parser.add_argument("--path", action="append", default=[], help="限定文件（可重复给；通配按 glob）")
    args = parser.parse_args(argv)
    return run(args.subcommand, args.project_root, args.diff_file, args.diff_range, args.path)


if __name__ == "__main__":
    sys.exit(main())
