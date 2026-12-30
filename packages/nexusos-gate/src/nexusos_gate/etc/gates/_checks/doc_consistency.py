"""检查类型: doc_consistency — md 文档一致性验证。

C9 用。当 changed_files 含 .md 时,提取 md 内容里的 NEXUS 相关引用,
验证实际存在(路径/端口/脚本/wikilink)。不一致 = WARN(提醒不硬拦)。

md 是活标准不是豁免品,改 md = 改标准,必须验证描述和实现一致。

查哪些行(任务 2612130131,未决池 #2618):改过的文件只查本次新增与修改的行,新文件的每一行都是新增行;
报出来的每一项带行号。从前按整份文件查,老文件改几行就会把它历史上积下的断引用全报出来,真假难辨。
改动行取自暂存区相对最新提交的差异(git diff --cached --unified=0),与门禁给本项的改动清单同一个口径
(file_size.py 的兜底取法是 git diff --cached --name-only --diff-filter=d)。取不到差异、或工作区与暂存区
不一致(差异里的行号对不上读到的内容)时退回整份查,并在结论里注明——多报不漏报。四类引用的判定规则没动。
"""

# Task1597 参数化：vault 根经 env/仓内推导解析，不再硬编码本机路径
try:
    from _vault_root import vault_root
except ImportError:  # 包模式加载（gate_engine 以子包形态 import 时）
    from ._vault_root import vault_root

try:
    import _gitcmd
except ImportError:  # silent: 包模式加载时按相对导入拿同目录的 _gitcmd
    from . import _gitcmd

import functools
import os
import re
from pathlib import Path

# NEXUS 合法端口(只认这些,其他 :NNNN 不检查)
# 19900: nexus_console.server 控制台端口（PID 实证监听；池#269③——gates README
#        历史更新记录行引用它曾触发 C9 误报，1657 补入）
_NEXUS_PORTS = {"11436", "11438", "11537", "19900", "19998", "4001"}

# Agent 启动脚本根（C9 校验文档引用用）。私有 Agent 目录缺省保留（live 行为不变），
# OSS/他机可经 env 指向自己的脚本目录。
_AGENT_SCRIPTS_ROOT = os.environ.get("NEXUS_AGENT_SCRIPTS_ROOT") or "~/.hermes/scripts"

# NEXUS 关键脚本/文件(验证在预期位置存在)
# 格式: (文件名, 候选根目录列表)
_KEY_SCRIPTS = {
    "start_tool.sh": [_AGENT_SCRIPTS_ROOT, None],  # None=全局搜索
    "gate_engine.py": ["05-System/自动化脚本/nexusos_xdr", None],
    "check_agent_versions.sh": ["05-System/自动化脚本", None],
    "nexus-monitor.sh": ["05-System/自动化脚本/nexus-monitor", None],
}


def _coerce_files(value, context: dict) -> list:
    """规整成 list[str]。处理 engine 把 list 占位符转 str 的情况。
    与 file_size.py 的 _coerce_files 同逻辑(ast.literal_eval 解 list repr)。
    """
    import ast
    if value is None:
        v = context.get("changed_files") or []
    else:
        v = value
    if isinstance(v, list):
        return [str(x) for x in v if x]
    if isinstance(v, str):
        s = v.strip()
        if not s or "{" in s:
            cv = context.get("changed_files") or []
            return [str(x) for x in cv if x] if isinstance(cv, list) else []
        if s.startswith("[") and s.endswith("]"):
            try:
                p = ast.literal_eval(s)
                if isinstance(p, list):
                    return [str(x) for x in p if x]
            except Exception:
                pass
            inner = s.strip("[]").strip()
            if not inner:
                return []
            return [x.strip().strip("'\"") for x in inner.split(",") if x.strip()]
        if "," in s:
            return [x.strip() for x in s.split(",") if x.strip()]
        return [s]
    return [str(v)] if v else []


def _prose_lines(text: str) -> list:
    """按行给出散文,带原始行号:围栏代码块(```/~~~)整段跳过,行内代码(`...`)抹成空格。

    规则与从前整份剥代码相同(与 scan_vault_wikilinks 的 strip_code 同逻辑),只是按行给。
    返回 [(原始行号从 1 起, 这一行的散文)]。「只查改动行」与「报出来的带行号」都靠它。
    """
    FENCE_RE = re.compile(r"^\s{0,3}(`{3,}|~{3,})")
    # 行内代码: CommonMark 等长闭合——N 个反引号开须等长闭合,旧版 `[^`\n]*`
    # 把 ``[[x]]`` 拆成两对空代码致 wikilink 暴露误报断链(未决#27,同 I2 修法)
    INLINE_RE = re.compile(r"(`+)[^`]*\1")
    out = []
    in_fence = False
    fence_marker = None
    for lineno, line in enumerate(text.splitlines(), 1):
        if in_fence:
            m = FENCE_RE.match(line)
            if m and m.group(1)[0] == fence_marker:
                in_fence = False
                fence_marker = None
            continue  # 围栏内跳过
        m = FENCE_RE.match(line)
        if m:
            in_fence = True
            fence_marker = m.group(1)[0]
            continue
        # 行内代码替换为空格(保留位置)
        line = INLINE_RE.sub(lambda mm: " " * len(mm.group(0)), line)
        out.append((lineno, line))
    return out


def _check_path_refs(text: str, project_root: str, issues: list) -> None:
    """检查散文中的路径引用(05-System/.../*.py, ~/.hermes/.../*.sh)。"""
    # 匹配 05-System/ 开头的路径 + ~/.hermes/ 路径
    path_re = re.compile(
        r"(?:05-System/[^\s`'\"<>|]+?\.(?:py|sh|yaml|yml|md))"
        r"|(?:~/\.hermes/[^\s`'\"<>|]+?\.(?:sh|py))"
    )
    for m in path_re.finditer(text):
        ref = m.group(0).rstrip(").,;:")
        # 展开 ~ 和 project_root
        if ref.startswith("~/"):
            full = os.path.expanduser(ref)
        elif ref.startswith("05-System/"):
            full = os.path.join(project_root, ref) if project_root else ref
        else:
            continue
        if not os.path.exists(full):
            # 只报前60字符避免超长
            issues.append(f"路径引用不存在: {ref[:60]}")


def _check_port_refs(text: str, issues: list) -> None:
    """检查散文中的 NEXUS 端口引用(只认5个合法端口)。"""
    port_re = re.compile(r":(\d{4,5})")
    for m in port_re.finditer(text):
        port = m.group(1)
        if port in _NEXUS_PORTS:
            continue  # 合法 NEXUS 端口
        # 不是 NEXUS 端口但格式像端口引用(:NNNN) → 提醒
        issues.append(f"端口引用非NEXUS端口: :{port}(合法: {','.join(sorted(_NEXUS_PORTS))})")


@functools.lru_cache(maxsize=None)
def _script_found(script_name: str, candidate_dirs: tuple, project_root: str) -> bool:
    """这个关键脚本在候选目录(或仓内浅搜)里找不找得到。判定与从前相同,只是按参数记住结果:
    现在按行查,同一个脚本会被很多行提到,不缓存就一行搜一遍全仓。"""
    found = False
    for d in candidate_dirs:
        if d is None:
            # 全局搜索(project_root 下 maxdepth 3)
            search_root = project_root or "."
            for root, dirs, files in os.walk(search_root):
                dirs[:] = [x for x in dirs if not x.startswith(".") and x != "__pycache__" and x != "node_modules"]
                # 限制深度
                depth = root[len(search_root):].count(os.sep)
                if depth >= 3:
                    dirs[:] = []
                    continue
                if script_name in files:
                    found = True
                    break
            if found:
                break
        else:
            d_expanded = os.path.expanduser(d) if d.startswith("~") else os.path.join(project_root or "", d)
            if os.path.exists(os.path.join(d_expanded, script_name)):
                found = True
                break
    return found


def _check_script_refs(text: str, project_root: str, issues: list) -> None:
    """检查关键脚本/命令引用是否存在。"""
    for script_name, candidate_dirs in _KEY_SCRIPTS.items():
        # 只在文本中实际提到时才检查(避免无谓文件系统操作)
        if script_name not in text:
            continue
        if not _script_found(script_name, tuple(candidate_dirs), project_root or ""):
            issues.append(f"脚本引用未找到: {script_name}")


def _check_wikilink_refs(text: str, project_root: str, issues: list) -> None:
    """检查 [[wikilink]] 引用的文件在 vault 中存在(basename 匹配)。"""
    wiki_re = re.compile(r"\[\[([^\]|#]+)(?:[#|][^\]]*)?\]\]")
    # 合法 target: 排除伪 wikilink(代码变量 [[True]] [[0,0]] 等)
    valid_target = re.compile(r"^[A-Za-z0-9_\-\u4e00-\u9fff\s/.]+$")
    for m in wiki_re.finditer(text):
        target = m.group(1).strip().replace(".md", "")
        if not valid_target.match(target):
            continue
        if target.endswith("/"):
            continue
        # basename 匹配: 在 vault 里找 {target}.md
        short = target.rsplit("/", 1)[-1]
        vault = project_root or "."
        # 只搜 2 层深度(性能)
        found = False
        for root, dirs, files in os.walk(vault):
            dirs[:] = [x for x in dirs if not x.startswith(".") and x != "__pycache__" and x != "node_modules"]
            depth = root[len(vault):].count(os.sep)
            if depth >= 4:
                dirs[:] = []
                continue
            if f"{short}.md" in files:
                found = True
                break
            if f"{target}.md" in files:
                found = True
                break
        if not found:
            issues.append(f"wikilink 断链: [[{target}]]")


_HUNK_RE = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,(\d+))? @@")
_DIFF_OPTIONS = ("--unified=0", "--no-color", "--no-ext-diff", "--no-textconv")


def _added_lines(diff_text: str) -> set:
    """从一份不带上下文的差异里取新文件侧的行号:新增与修改的行都在新文件侧。
    表头 @@ -旧起[,旧长] +新起[,新长] @@;新长省略按 1 计,新长为 0 是纯删除、没有新行。"""
    lines = set()
    for line in diff_text.splitlines():
        m = _HUNK_RE.match(line)
        if not m:
            continue
        start = int(m.group(1))
        count = 1 if m.group(2) is None else int(m.group(2))
        lines.update(range(start, start + count))
    return lines


def _changed_lines(project_root: str, rel_path: str) -> tuple:
    """这次改动落在哪些行(改过的文件,平时门禁走的这条路)。返回 (行号集合, 说明);
    集合为 None 表示取不到、要退回整份查,说明写原因。

    差异取暂存区相对最新提交、不带上下文:git diff --cached --unified=0 -- <路径>——与门禁给本项的
    改动清单同一个口径(file_size.py 的兜底是 git diff --cached --name-only --diff-filter=d)。
    文件读的是工作区那一份:工作区与暂存区不一致时差异里的行号对不上读到的内容,也按取不到处理。
    """
    if not project_root:
        return None, "没有仓根,取不到差异"
    rc, out, _err = _gitcmd.run_git(["diff", "--cached", *_DIFF_OPTIONS, "--", rel_path], project_root)
    if rc != 0:
        return None, f"取不到差异(git diff 退出码 {rc})"
    added = _added_lines(out)
    if not added:
        return None, "暂存区相对最新提交没有这个文件的差异"
    rc, _out, _err = _gitcmd.run_git(["diff", "--quiet", "--", rel_path], project_root)
    if rc != 0:
        return None, "工作区与暂存区不一致,差异里的行号对不上"
    return added, ""


def _split_rev_range(rev_range: str) -> tuple:
    """把 A..B 拆成 (A, B);只认这一种写法。"""
    base, sep, end = rev_range.partition("..")
    if not sep or not base.strip() or not end.strip():
        raise ValueError(f"rev_range 的写法是 A..B,收到的是: {rev_range!r}")
    return base.strip(), end.strip()


def _range_inputs(project_root: str, rel_path: str, rev_range: str) -> tuple:
    """按提交区间取 (区间末提交里的文件内容, 这一区间里新增与修改的行)。验收时对着历史提交回放用:
    内容取 git show <区间末>:<路径>,改动行取 git diff --unified=0 A..B -- <路径>。取不到内容回 (None, None)。"""
    _base, end = _split_rev_range(rev_range)
    rc, content, _err = _gitcmd.run_git(["show", f"{end}:{rel_path}"], project_root)
    if rc != 0:
        return None, None
    rc, out, _err = _gitcmd.run_git(["diff", *_DIFF_OPTIONS, rev_range, "--", rel_path], project_root)
    return content, (_added_lines(out) if rc == 0 else None)


def _range_md_files(project_root: str, rev_range: str) -> list:
    """提交区间里改动的 md(不含删除的)。取不到就当没有。"""
    rc, out, _err = _gitcmd.run_git(["diff", "--name-only", "--diff-filter=d", rev_range, "--", "*.md"], project_root)
    if rc != 0:
        return []
    return [line.strip() for line in out.splitlines() if line.strip().endswith(".md")]


def _file_issues(content: str, changed, project_root: str) -> list:
    """一个 md 里落在改动行上的问题,每条带行号(L行号: …)。changed 是改动行的行号集合;
    None 表示取不到改动行,这时整份都查。不去重、不截断,由调用方整理。"""
    file_issues = []
    for lineno, line in _prose_lines(content):
        if changed is not None and lineno not in changed:
            continue  # 没改动的行不查
        before = len(file_issues)
        _check_path_refs(line, project_root, file_issues)
        _check_port_refs(line, file_issues)
        _check_script_refs(line, project_root, file_issues)
        _check_wikilink_refs(line, project_root, file_issues)
        for i in range(before, len(file_issues)):
            file_issues[i] = f"L{lineno}: {file_issues[i]}"
    return file_issues


def check(params: dict, context: dict, agent: str) -> tuple:
    """C9: md 文档一致性验证——只查本次新增与修改的行。

    Returns:
        (passed: bool, detail: str) — passed=True(软WARN不拦),
        detail 含不一致项列表(gate_engine 根据 severity=WARN 自动归类)。
    """
    files = _coerce_files(params.get("files"), context)
    project_root = (params.get("project_root") or context.get("project_root") or "").strip()
    if isinstance(project_root, str) and "{" in project_root:
        project_root = context.get("project_root", "").strip()
    # 验收回放入口(任务 2612130131):给了提交区间,内容与改动行都按区间取,不读工作区
    rev_range = str(params.get("rev_range") or context.get("rev_range") or "").strip()

    # 只检查 .md 文件
    md_files = [f for f in files if f.endswith(".md")]
    if not md_files and not rev_range:
        return True, "无 md 改动,跳过文档一致性检查"

    # project_root 默认值(vault 根)
    if not project_root:
        project_root = vault_root()
    if not md_files:
        md_files = _range_md_files(project_root, rev_range)

    all_issues = []
    whole_files = []      # 取不到改动行、退回整份查的文件: (文件名, 原因)
    files_checked = 0

    for md_file in md_files:
        p = Path(md_file).expanduser()
        if not p.is_absolute() and project_root:
            p = Path(project_root) / md_file
        if rev_range:
            # 读 md 内容(按区间末提交)
            content, changed = _range_inputs(project_root, md_file, rev_range)
            if content is None:
                continue  # 区间末提交里没有这个文件(已删),不报
            why = "按区间取不到差异"
        else:
            # 读 md 内容(支持相对/绝对/带~路径)
            if not p.exists():
                continue  # 文件不存在可能是已删,不报
            try:
                content = p.read_text(encoding="utf-8", errors="replace")
            except OSError:  # silent: 读不了的文件按已删或不完整处理，与下一行「不报」同一个意思
                continue
            changed, why = _changed_lines(project_root, md_file)
        if changed is None:
            whole_files.append((p.name, why))
        files_checked += 1

        file_issues = _file_issues(content, changed, project_root)

        if file_issues:
            # 去重 + 限制每文件最多报5个(防刷屏)
            seen = set()
            unique = []
            for iss in file_issues:
                if iss not in seen:
                    seen.add(iss)
                    unique.append(iss)
            for iss in unique[:5]:
                all_issues.append(f"{p.name}: {iss}")

    note = ""
    if whole_files:
        note = (f";其中 {len(whole_files)} 个 md 取不到改动行、按整份查("
                + "; ".join(f"{name}: {reason}" for name, reason in whole_files[:5]) + ")")
    if not all_issues:
        return True, f"文档一致性通过(检查 {files_checked} 个 md,引用均存在{note})"

    # 有不一致 = WARN(passed=False, 但 severity=WARN 不硬拦)
    return False, f"文档不一致({len(all_issues)} 项): " + "; ".join(all_issues[:3]) + note
