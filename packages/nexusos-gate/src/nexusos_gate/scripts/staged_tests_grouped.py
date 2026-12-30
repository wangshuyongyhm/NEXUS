#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""staged_tests_grouped.py — 代码门禁 C5 的分组跑测试助手（Task 2611231130；任务 2612130228 改成先按包分组）。

背景一（Task 2611231130）：C5 把暂存区里的测试文件放进**同一次** `pytest` 跑。暂存了两份同名测试文件
（部署位 `nexusos_xdr/etc/hooks/test_state_transition_guard.py` 与包内
`pypi/nexusos-xdr/tests/test_state_transition_guard.py`，内容不同）时，pytest 默认
按「把测试所在目录插进模块搜索路径」的方式导入，两个同名模块撞车 → 收集错误
（`import file mismatch`），每一份单独跑都是过的。主控 11-25 22:50 提交被这一项拦下。

背景二（任务 2612130228，未决池 #2680）：只按文件名分组时，**不同包的用例会落进同一次会话互相干扰**。
实测（主控 12-13 06:32 的入库预演；本单 12:54 逐对组合复跑）：三张单的九份用例并在一组 8 败 5 错；
逐对组合只有「知识库包 + 总线包」失败，其余组合与各自单跑都全过。原因：总线包测试目录的 conftest.py
在 pytest_configure 里装「测试进程对外零副作用」的闸（_xdr_outbound_gate.py）——那是**会话级**的，
同一次会话里之后跑的每一个用例都受它管；知识库包的用例要在回滚的事务里连本机 PostgreSQL、起一个只听
本机端口的接口实例，被闸当成「数据库连接」「网络连接」挡下（13 条失败与报错全是 OutboundBlocked，
报错文本指向总线包的闸模块，看上去就像报错的节点挂在别的包名下）。每个包的 conftest、夹具与搜索路径
都是照「本目录的用例」设计的，只对本包合法，跨包同组就会漏到别人身上。

改法：跑之前**先按包分组，包内再按文件名（basename）分组**，每组各跑一次 pytest，整体结果取各组最差
（保持既有「rc=0 或 rc=5(no tests collected) 算过」的口径）。包根怎么认（规则只有两条，都在 package_of 里）：
  ① 路径里有一段是 pypi：它后面那一段就是包名（例：…/pypi/nexusos-mem/tests/x.py → nexusos-mem）；
  ② 路径里有一段是 自动化脚本（脚本总目录）：它后面还有目录的，第一级目录算一个包
     （例：…/自动化脚本/nexusos_xdr/x.py → nexusos_xdr）；文件直接放在脚本总目录下的归 scripts-root；
  两条都不认得的归 other 组。
只有一个包时行为与改前完全一样：包内按文件名去重后仍然是一组，输出逐字相同（不带包名）。
有两个以上的包时第一行写「by package, then basename」，每个组的组名那一行用方括号写出包名。
结论行 `C5: groups=N result=…` 的格式不变（提交钩子与门禁读它）。

时限（任务 2612130228）：只有一组时不设总上限，这一组照旧最多等 GROUP_TIMEOUT 秒（与改前相同）。
有一组以上时串行跑会超 C5 在 code.yaml 里的 120 秒，所以脚本自己设总上限 TOTAL_BUDGET 秒（缺省 100，
给起进程与收尾留余量）：每组最多等「GROUP_TIMEOUT」与「总上限里剩下的时间」里小的那个；总上限用完之后
还没跑的组不跑，直接按失败处理并写明——结论行一定出得来。

为什么不用 `--import-mode=importlib`：那种导入方式不把测试所在目录插进搜索路径，
依赖「从同目录导入辅助模块」的测试会坏（C5 的工作目录是 Vault 根，不是测试目录）。
本助手只改「怎么分组」，不动 pytest 的导入方式。

测试进程的环境由 test_env() 给：剥掉 git 钩子留下的四个定位变量、所有以 GIT_CONFIG_ 开头的配置注入变量与单数的
GIT_CONFIG；全局、系统两级 git 配置各指到本次运行新建的空文件——测试里写 --global、--system 落到临时文件，
碰不到真实的 ~/.gitconfig。HOME 不动（有的测试要读真实家目录下的夹具）。

输入：stdin 逐行读取暂存的测试文件路径（不按空格分词——路径里有中文与空格）。
输出：`C5: … -> N group(s) by …`，每组一行组名与 pytest 尾部几行。
退出码：0 全部通过（rc∈{0,5}）；1 有组失败；2 用法错误。
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
import time
from typing import List

TAIL_LINES = 5
GIT_LOCATION_VARS = ("GIT_DIR", "GIT_INDEX_FILE", "GIT_WORK_TREE", "GIT_PREFIX")
GIT_CONFIG_FILES = {"GIT_CONFIG_GLOBAL": "gitconfig.global", "GIT_CONFIG_SYSTEM": "gitconfig.system"}
GIT_CONFIG_PREFIX = "GIT_CONFIG_"
GIT_CONFIG_FILE_VAR = "GIT_CONFIG"

GROUP_TIMEOUT = 110     # 每组最多等多少秒（任务 2611231130 起就是这个数；只有一组时不变）
TOTAL_BUDGET = 100      # 一组以上时全部组合计最多用多少秒；C5 在 code.yaml 里的时限是 120 秒
MIN_GROUP_SECONDS = 5   # 总上限里剩下的时间不到这个数就不起这一组了（起了也跑不完）
PYPI_SEGMENT = "pypi"
SCRIPTS_ROOT_SEGMENT = "自动化脚本"
SCRIPTS_ROOT_PACKAGE = "scripts-root"
OTHER_PACKAGE = "other"


def test_env() -> dict:
    """起测试进程用的环境：去掉 git 钩子留下的定位变量与配置注入变量，并把全局、系统两级 git 配置指到临时文件。

    为什么：提交钩子里这些变量指向外层仓；测试要是在临时目录里建小仓，
    git init / add / commit 会顺着它们作用到外层仓上——任务 2612041631 实证
    把主仓配置改成了 bare、往任务分支塞了一个假提交。去掉之后，测试里的 git 命令只能按当前目录找仓库。
    全局与系统两级配置同理要隔离开：各指到本次运行新建的空文件，测试里写 --global、--system
    落到临时文件，碰不到真实的 ~/.gitconfig（红队第三轮：原先只剥变量、HOME 原样透传）。
    以 GIT_CONFIG_ 开头的变量一律不传：GIT_CONFIG_COUNT 连同 GIT_CONFIG_KEY_n / GIT_CONFIG_VALUE_n
    会让 git 把外层环境里的键值当成额外配置，测试进程读到的是伪造的配置视图（红队第四轮甲，任务 2612072065）；
    按前缀统一剥掉，零散带着的 KEY_n 也带不进来。单数的 GIT_CONFIG 也去掉：git config 命令拿它当仓库级
    配置文件，按前缀够不到（任务 2612072065 自检实测，git 2.53.0）。
    临时文件留在临时目录里，不清不删。
    """
    env = {key: value for key, value in os.environ.items()
           if key not in GIT_LOCATION_VARS and key != GIT_CONFIG_FILE_VAR
           and not key.startswith(GIT_CONFIG_PREFIX)}
    config_dir = tempfile.mkdtemp(prefix="nexus-gate-c5-")
    for var, name in GIT_CONFIG_FILES.items():
        path = os.path.join(config_dir, name)
        with open(path, "x", encoding="utf-8"):
            pass
        env[var] = path
    return env


def _now() -> float:
    """现在的时间（秒，只用来算还剩多少）。单独成一个函数，用例好换成假的时钟来测总上限。"""
    return time.monotonic()


def package_of(path: str) -> str:
    """这一份用例属于哪个包。规则写在文件头：pypi 后面那一段；否则脚本总目录后面的第一级目录；都不认得归 other。"""
    parts = [p for p in re.split(r"[\\/]+", path) if p]
    for i, part in enumerate(parts):
        if part == PYPI_SEGMENT and i + 2 < len(parts):
            return parts[i + 1]
    for i, part in enumerate(parts):
        if part == SCRIPTS_ROOT_SEGMENT:
            rest = parts[i + 1:]
            return rest[0] if len(rest) >= 2 else SCRIPTS_ROOT_PACKAGE
    return OTHER_PACKAGE


def group_by_basename(files: List[str]) -> List[List[str]]:
    """同名分到不同组：贪心地把每个文件放进「第一个还没占同名」的组。

    返回组的顺序稳定（按首次出现），组数 = 出现的最大同名重复数（无重复时恒为 1 组）。
    """
    groups: List[List[str]] = []
    for path in files:
        base = path.rsplit("/", 1)[-1]
        for grp in groups:
            if all(p.rsplit("/", 1)[-1] != base for p in grp):
                grp.append(path)
                break
        else:
            groups.append([path])
    return groups


def group_by_package(files: List[str]) -> List[List[str]]:
    """先按包分组，包内再按文件名分组。组的顺序：按包第一次出现的先后，包内的次序与只按文件名分组时相同。"""
    by_pkg: dict = {}
    for path in files:
        by_pkg.setdefault(package_of(path), []).append(path)
    groups: List[List[str]] = []
    for pkg in by_pkg:
        groups.extend(group_by_basename(by_pkg[pkg]))
    return groups


def main(argv: List[str]) -> int:
    if any(a in ("-h", "--help") for a in argv):
        print(__doc__)
        return 0
    files = [line.strip() for line in sys.stdin if line.strip()]
    if not files:
        print("C5: no test files on stdin, nothing to run")
        return 0
    groups = group_by_package(files)
    packages = [package_of(grp[0]) for grp in groups]
    multi = len(set(packages)) > 1
    how = "package, then basename" if multi else "basename"
    print(f"C5: {len(files)} staged test file(s) -> {len(groups)} group(s) by {how}")
    worst = 0
    # 总上限只管「一组以上」的情形；只有一组时与改前完全一样（这一组照旧最多等 GROUP_TIMEOUT 秒）
    deadline = _now() + TOTAL_BUDGET if len(groups) > 1 else None
    for idx, grp in enumerate(groups, 1):
        names = ", ".join(p.rsplit("/", 1)[-1] for p in grp)
        label = f" [{packages[idx - 1]}]" if multi else ""
        print(f"--- group {idx}/{len(groups)} ({len(grp)} file(s)){label}: {names}")
        limit = GROUP_TIMEOUT
        if deadline is not None:
            left = deadline - _now()
            if left < MIN_GROUP_SECONDS:
                print(f"--- group {idx} 没跑：一组以上的总上限（{TOTAL_BUDGET} 秒）已用完，按失败处理")
                worst = 1
                continue
            limit = min(GROUP_TIMEOUT, left)
        try:
            # 2612292031：-p no:cacheprovider——新 checkout / 新工作树里没有 .pytest_cache，
            # pytest 默认的 cacheprovider 会在仓根建目录，被 nexusos_xdr 的「对外零副作用闸」
            # 当成对外写拦下（oc 在 2612291618 报告关键发现 ③ 定位）。关掉缓存插件后
            # pytest 不写 .pytest_cache，新工作树跑 nexusos_xdr 测试不再误拦；
            # 老工作区已有缓存目录的行为不受影响（该插件只写不读判绿）。
            proc = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", *grp],
                                  capture_output=True, text=True, timeout=limit, env=test_env())
            out = (proc.stdout + proc.stderr).strip().splitlines()
            for line in out[-TAIL_LINES:]:
                print(line)
            rc_note = "OK" if proc.returncode in (0, 5) else "FAIL"
            print(f"--- group {idx} rc={proc.returncode} {rc_note}")
            if proc.returncode not in (0, 5):
                worst = 1
        except subprocess.TimeoutExpired:
            print(f"--- group {idx} 超时（>{int(limit)}s），按失败处理")
            worst = 1
    print(f"C5: groups={len(groups)} result={'FAIL' if worst else 'OK'}")
    return worst


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
