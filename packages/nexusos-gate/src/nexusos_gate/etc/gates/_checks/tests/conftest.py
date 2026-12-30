"""_checks/tests 自举：未安装/任意 cwd 也能直接跑（C5 staged 测试/CI 友好，1959）。

C5 从 PROJECT_ROOT 跑 staged 测试时 nexusos_gate 可能解析到全局 editable
（=main 树旧码）——此处把本包 src 插到 sys.path 首位，保证测的是本树代码。

2611111776 追加：Vault 根锚定——fixture 依赖 NEXUS_VAULT_ROOT，裸跑无 env 时
假红（1773 实测）。从 __file__ 向上推导（05-System+AGENTS.md 双锚），
setdefault 写入（显式 env 优先不覆盖）。
"""
import os
import sys
from pathlib import Path

_src = Path(__file__).resolve().parents[5]
if str(_src) not in sys.path:
    sys.path.insert(0, str(_src))


def _derive_vault_root() -> str:
    """从 conftest 所在目录向上找 Vault 根（05-System/ 与 AGENTS.md 双锚）。"""
    here = Path(__file__).resolve().parent
    for p in [here, *here.parents]:
        if (p / "05-System").is_dir() and (p / "AGENTS.md").is_file():
            return str(p)
    return ""


_vault = _derive_vault_root()
if _vault:
    os.environ.setdefault("NEXUS_VAULT_ROOT", _vault)


# ── 任务 2612121530：这个子目录有两种跑法，跟闸打交道的东西在这里统一给入口 ──
# 经部署目录跑（pytest nexusos_xdr/…）带闸：祖先目录的 conftest 在收集之前就导入了 _xdr_outbound_gate；
# 按真实路径跑（pypi/nexusos-gate/src/…，提交前代码门禁只跑暂存的测试文件时走的就是它）不带闸。
import contextlib  # noqa: E402
import subprocess  # noqa: E402
import tempfile  # noqa: E402

import pytest  # noqa: E402


def _gate():
    """装了的闸；没有闸的那一遍返回 None。只认已经导入的那个名字，不去别处找、不造假模块。"""
    return sys.modules.get("_xdr_outbound_gate")


def _in_a_temp_subdir(cwd) -> bool:
    """工作目录是系统临时目录下面的某个子目录（不是系统临时目录本身）。解析不了的路径不认。"""
    if not cwd:
        return False
    try:
        p = Path(os.fsdecode(cwd) if isinstance(cwd, bytes) else str(cwd)).resolve()
        top = Path(tempfile.gettempdir()).resolve()
    except OSError:  # silent: 解析不了的路径不放行
        return False
    return p != top and top in p.parents


@pytest.fixture(autouse=True)
def _git_in_temp_repos_allowed(monkeypatch):
    """用例在临时目录里建 git 仓时要真跑 git（建仓、提交、改名、看差异）——git 不在闸的只读名单里，
    每一次 git 子进程都经闸显式放行并带着理由；工作目录不在临时目录子目录里的 git 不碰，照旧过闸的判定。
    同时把这些 git 子进程的全局与系统级配置关掉：别名、textconv、fsmonitor 这类由配置带起来的程序就不会被带起来。
    没有闸的那一遍只做配置隔离（放行入口是空上下文）。"""
    gate = _gate()
    real_run = subprocess.run

    def run(cmd, *args, **kwargs):
        if (isinstance(cmd, (list, tuple)) and cmd and os.path.basename(str(cmd[0])) == "git"
                and _in_a_temp_subdir(kwargs.get("cwd"))):
            env = kwargs.pop("env", None)
            kwargs["env"] = {**(env if env is not None else os.environ),
                             "GIT_CONFIG_GLOBAL": os.devnull, "GIT_CONFIG_NOSYSTEM": "1"}
            if gate is not None and hasattr(gate, "allow"):
                with gate.allow("在用例建于临时目录的仓里跑 git（建仓、提交、改名、看差异）：动作只落在那个临时仓里，全局与系统级的 git 配置关掉，不连网"):
                    return real_run(cmd, *args, **kwargs)
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", run)
    yield


@pytest.fixture
def outbound_allow():
    """给要起真子进程的用例用：有闸就是闸的显式放行，没有闸就是空上下文。
    用法：with outbound_allow("理由"): …——理由照闸的规矩写：这个动作做什么、落在哪、为什么不对外。"""
    gate = _gate()
    if gate is not None and hasattr(gate, "allow"):
        return gate.allow
    return lambda _reason: contextlib.nullcontext()
