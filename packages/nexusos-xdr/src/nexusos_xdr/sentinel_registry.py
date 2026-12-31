#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""sentinel_registry.py — 哨兵登记表（池 #3182 甲线配套；任务 2612240105）。

Stop 钩子守卫 sentinel_guard.py 在主控收尾时查这张表：LOOP 在跑而表里没有活哨兵，就拦下这一轮让主控先把哨兵挂上
（池 #3166：主控睡着后收不到求批，靠人发现）。哨兵是主控挂在后台的等待任务（完成时给会话排一条输入）；
这里只管登记与判活，不管起进程。

登记表 ~/.nexus/xdr/sentinel-registry.json，形态是列表，一条一个哨兵。守卫按同一形态只读、不 import 本模块
（钩子进程只用标准库），两边口径由 test_2612240105_sentinel_guard.py 的漂移用例钉死：
    [{"sentinel_id": str, "pid": int, "registered_ts": epoch, "expires_ts": epoch, "loop_id": str}]
判活 = pid 还在（kill(pid, 0)，不发信号只探活）且 expires_ts > now。pid 不在、过期都算死；
字段残缺的条目按死处理，一条坏数据不拖垮判活。

命令行：
    python3 -m nexusos_xdr.sentinel_registry register --pid <PID> [--loop <LOOP编号>] [--ttl 秒] [--id <哨兵名>]
    python3 -m nexusos_xdr.sentinel_registry list [--json] [--all]     缺省只列活的，--all 连死的列
    python3 -m nexusos_xdr.sentinel_registry purge                     清掉死的，打印清了几条
    python3 -m nexusos_xdr.sentinel_registry check [--loop <编号>]       有活哨兵退出 0，没有退出 1
路径可用 NEXUS_SENTINEL_REGISTRY 覆盖；缺省时长 NEXUS_SENTINEL_TTL 秒（测试全指临时文件、探活可注入）。
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import sys
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Iterable, Optional

DEFAULT_TTL_SEC = float(os.environ.get("NEXUS_SENTINEL_TTL", "7200"))
ENTRY_KEYS = ("sentinel_id", "pid", "registered_ts", "expires_ts", "loop_id")
Probe = Callable[[int], bool]


def registry_path() -> Path:
    return Path(os.environ.get("NEXUS_SENTINEL_REGISTRY") or (Path.home() / ".nexus" / "xdr" / "sentinel-registry.json"))


def _path(path: Optional[Path]) -> Path:
    return Path(path) if path is not None else registry_path()


def pid_alive(pid) -> bool:
    """pid 还在不在。kill(pid, 0) 不发信号只探活；别的用户的进程也在（PermissionError），算在。"""
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (TypeError, ValueError, OverflowError, OSError):
        return False
    return True


def load(path: Optional[Path] = None) -> list:
    """读登记表。文件不在、读不了、顶层不是列表，都按空表；列表里不是对象的条目丢掉。"""
    try:
        data = json.loads(_path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [entry for entry in data if isinstance(entry, dict)] if isinstance(data, list) else []


@contextmanager
def _locked(path: Path):
    """读改写期间持锁，几个窗口同时登记时不互相覆盖。锁文件与登记表同目录。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path.with_name(path.name + ".lock"), "a", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def save(entries: Iterable[dict], path: Optional[Path] = None) -> None:
    """原子写回：同目录临时文件→回读核对→整体替换。读到的一方不会读到写了一半的内容。"""
    target = _path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(list(entries), ensure_ascii=False, indent=1)
    json.loads(text)
    tmp = target.with_name(f".{target.name}.{os.getpid()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, target)


def entry_alive(entry: dict, now: float, probe: Probe = pid_alive) -> bool:
    """一条登记此刻算不算活：字段齐全能转成数、没过期、pid 还在。"""
    try:
        pid = int(entry["pid"])
        expires = float(entry["expires_ts"])
    except (KeyError, TypeError, ValueError):
        return False
    return expires > now and probe(pid)


def live_entries(now: Optional[float] = None, path: Optional[Path] = None, probe: Probe = pid_alive,
                 loop_id: Optional[str] = None) -> list:
    """活着的登记；给了 loop_id 就只要挂在它名下的。"""
    now = time.time() if now is None else float(now)
    alive = [entry for entry in load(path) if entry_alive(entry, now, probe)]
    if loop_id is not None:
        alive = [entry for entry in alive if str(entry.get("loop_id") or "") == loop_id]
    return alive


def has_live(loop_id: Optional[str] = None, now: Optional[float] = None, path: Optional[Path] = None,
             probe: Probe = pid_alive) -> bool:
    return bool(live_entries(now, path, probe, loop_id))


def register(pid: int, loop_id: str = "", ttl: Optional[float] = None, sentinel_id: Optional[str] = None,
             now: Optional[float] = None, path: Optional[Path] = None, probe: Probe = pid_alive) -> dict:
    """登记一个哨兵，返回写进去的那条。pid 不在就不登记（登记一个已经死掉的进程没有意义）。
    顺手把表里已经死掉的条目清掉；同名的旧登记被新登记顶替。"""
    now = time.time() if now is None else float(now)
    ttl = DEFAULT_TTL_SEC if ttl is None else float(ttl)
    if not probe(pid):
        raise ValueError(f"pid {pid} 不在，登记不了")
    target = _path(path)
    entry = {"sentinel_id": sentinel_id or f"s-{int(pid)}-{int(now)}", "pid": int(pid),
             "registered_ts": int(now), "expires_ts": int(now + ttl), "loop_id": str(loop_id or "")}
    with _locked(target):
        entries = [old for old in load(target)
                   if entry_alive(old, now, probe) and old.get("sentinel_id") != entry["sentinel_id"]]
        entries.append(entry)
        save(entries, target)
    return entry


def purge_expired(now: Optional[float] = None, path: Optional[Path] = None, probe: Probe = pid_alive) -> int:
    """清掉死的（过期或 pid 不在），返回清了几条。"""
    now = time.time() if now is None else float(now)
    target = _path(path)
    with _locked(target):
        entries = load(target)
        alive = [entry for entry in entries if entry_alive(entry, now, probe)]
        removed = len(entries) - len(alive)
        if removed:
            save(alive, target)
    return removed


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="sentinel_registry", description="哨兵登记表：LOOP 在跑时主控挂在后台的等待任务。")
    sub = parser.add_subparsers(dest="cmd", required=True)
    reg = sub.add_parser("register", help="登记一个哨兵")
    reg.add_argument("--pid", type=int, required=True)
    reg.add_argument("--loop", default="", help="LOOP 编号；留空算挂在任何在跑的 LOOP 名下")
    reg.add_argument("--ttl", type=float, default=None, help="多少秒后失效（缺省 NEXUS_SENTINEL_TTL 或 7200）")
    reg.add_argument("--id", default=None, help="哨兵名；不给就按 pid 与登记时刻起")
    lst = sub.add_parser("list", help="列登记")
    lst.add_argument("--json", action="store_true")
    lst.add_argument("--all", action="store_true", help="连死的一起列")
    sub.add_parser("purge", help="清掉死的")
    chk = sub.add_parser("check", help="有没有活哨兵")
    chk.add_argument("--loop", default=None)
    args = parser.parse_args(argv)

    if args.cmd == "register":
        try:
            entry = register(args.pid, args.loop, args.ttl, args.id)
        except ValueError as exc:
            print(str(exc), file=sys.stderr)
            return 2
        print(json.dumps(entry, ensure_ascii=False))
        return 0
    if args.cmd == "list":
        entries = load() if args.all else live_entries()
        if args.json:
            print(json.dumps(entries, ensure_ascii=False, indent=1))
        elif not entries:
            print("（没有活哨兵）" if not args.all else "（登记表是空的）")
        else:
            for entry in entries:
                left = int(float(entry.get("expires_ts") or 0) - time.time())
                print(f"{entry.get('sentinel_id')}  pid={entry.get('pid')}  loop={entry.get('loop_id') or '-'}  剩 {left}s")
        return 0
    if args.cmd == "purge":
        print(f"清了 {purge_expired()} 条")
        return 0
    if args.cmd == "check":
        return 0 if has_live(args.loop) else 1
    return 2


if __name__ == "__main__":
    sys.exit(main())
