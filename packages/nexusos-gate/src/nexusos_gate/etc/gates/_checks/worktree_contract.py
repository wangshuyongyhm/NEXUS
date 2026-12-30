"""检查类型: worktree_contract — dispatch gate D8「代码任务 worktree 契约」（Task 1376）。

机制背景：9 worktree/9 分支漂移两次造成修复丢失（1340/1346、Build43），用户拍板
方案 A（单集成仓+任务级 worktree）。D8 在派发源头强制：含代码改动的任务书必须带
「worktree 契约」段（基线=集成仓 main、nexus-wt start/done 命令行、merge 回 main），
否则 REJECT——机制不靠自觉。

判定：
  1. 任务书不含代码改动关键词（lib/ .dart .py .sh src/）→ 非代码任务，跳过（pass）。
  2. 含代码关键词 → 契约关键词（nexus-wt / 集成仓 main / merge 回 main）任二命中 → pass；
     否则 REJECT（提示补模板段，模板见 task-spec §9）。

任务 2612111841：任务书头部声明了 writes（写入范围）时，按声明判是不是代码任务——
范围里没有代码文件（声明只读，或只有文档类文件）就直接通过并说明；有代码文件才是代码任务，
契约关键词的要求不变。没声明 writes 时，与上面两条逐字相同（历史上两千多份任务书都没有声明）。
writes 的解析与「这项范围里有没有代码」的判断在 _writescope.py（不是插件，D7 也用它）。
"""
import re
from pathlib import Path

try:
    import _writescope
except ImportError:
    from . import _writescope

_CODE_KW_RE = re.compile(r"lib/|\.dart|\.py|\.sh\b|src/")
_CONTRACT_KWS = ("nexus-wt", "集成仓 main", "merge 回 main")


def check(params: dict, context: dict, agent: str) -> tuple:
    """
    params: (无特殊参数)
    context: task_dir（dispatch gate required）
    返回: (passed, detail)
    """
    task_dir = context.get("task_dir", "")
    task_md = str(Path(task_dir) / "input" / "task.md")
    if not Path(task_md).is_file():
        # 池 #826②（B3）：缺文件 ≠ 跳过。"无法校验"必须显式失败，否则任务书丢了
        # 契约段也一路绿灯（B1a 实测到的假绿形态）。
        return False, (
            f"task.md 不存在（{Path(task_md).parent}），worktree 契约无法校验"
            "——这不是「跳过」：缺任务书先修 D1 项"
        )

    try:
        text = Path(task_md).read_text(encoding="utf-8", errors="ignore")
    except OSError as e:
        return False, f"task.md 读取失败（契约无法校验，不放行）: {e}"

    declared, patterns, note = _writescope.parse_writes(text)
    if declared:
        # 2612111841：按声明的写入范围判。拿不准算代码（见 _writescope.looks_like_code）。
        code = [p for p in patterns if _writescope.looks_like_code(p)]
        if not code:
            what = "只读（writes 为空）" if not patterns else "只有文档类文件（%d 项）" % len(patterns)
            return True, "按声明的写入范围判定：%s，不是代码任务，D8 通过%s" % (what, ("；" + note) if note else "")
        hits = [k for k in _CONTRACT_KWS if k in text]
        if len(hits) >= 2:
            return True, ("按声明的写入范围判定（含代码文件 %d 项，如 %s）；worktree 契约命中 %d/3: %s"
                          % (len(code), code[0], len(hits), hits))
        return False, (
            "按声明的写入范围判定（含代码文件 %d 项，如 %s）：代码任务缺 worktree 契约（命中 "
            % (len(code), code[0])
            + f"{len(hits)}/3 {hits}，需 ≥2：nexus-wt / 集成仓 main / merge 回 main）。"
            "补任务书「worktree 契约」段——模板直接抄 task-spec §9"
        )

    if not _CODE_KW_RE.search(text):
        return True, "非代码任务（无 lib/.dart/.py/.sh/src 关键词），D8 跳过"

    hits = [k for k in _CONTRACT_KWS if k in text]
    if len(hits) >= 2:
        return True, f"worktree 契约命中 {len(hits)}/3: {hits}"
    return False, (
        "代码任务缺 worktree 契约（命中 "
        f"{len(hits)}/3 {hits}，需 ≥2：nexus-wt / 集成仓 main / merge 回 main）。"
        "补任务书「worktree 契约」段——模板直接抄 task-spec §9"
    )
