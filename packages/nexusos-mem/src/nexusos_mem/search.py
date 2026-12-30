#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
nexus.search — 知识库搜索引擎（task 239 #1：从 shared.py 拆出）

单一职责: 实现 PostgreSQL FTS + ILIKE + zvec 三路融合搜索。

接口:
    pgvector_search(conn, query, top_k, ...) → List[dict]
        主路：向量 ∪ FTS 并集融合 + 父文档去重（task 253 P1-3）
    pg_fts_search(conn, query, top_k, ...) → List[dict]
        纯 PostgreSQL 全文+子串匹配
    fts_fallback_search(conn, query, top_k, ...) → List[dict]
        embedding 全表缺失时的降级路径

历史: task 236 P0-4 在 shared.py 中新增了 _zvec_search()。task 245 zvec 退役、
task 253 pgvector_search 成为主路并清理了 zvec 死分支（zvec_semantic_search /
hybrid_search / use_zvec 参数均已移除）。
"""

import os
import re
import time
import json
import math
from datetime import datetime, timezone
from pathlib import Path  # Task 282 P2-4: _load_term_dict 用 Path 读 config YAML
from typing import Any, List, Optional

import logging

import psycopg2
import psycopg2.extras

logger = logging.getLogger("nexusos_mem.search")


# ---------------------------------------------------------------------------
# task 245: BGE-M3 嵌入模型单例 + pgvector 向量搜索
# ---------------------------------------------------------------------------
# 替代 zvec subprocess 桥接：模型在进程内懒加载（首次 ~5s），后续复用。
# 短命进程（cron/CLI）每次付一次加载成本；长命进程（Hermes）常驻。

_BGE_M3_MODEL = None
BGE_M3_NAME = "BAAI/bge-m3"
BGE_M3_DIM = 1024
# 嵌入输入截断（与 embed_corpus.DOC_MAX_CHARS 一致；BGE-M3 max 8192 tokens）
EMBED_MAX_CHARS = 4000

# task 253 P1-7: 常驻 embed worker（nexus.embed_server）。
# encode_query 优先走 worker(任意 Python 版本零重依赖)，worker 不可用时
# 降级到进程内本地模型（需 3.11 + sentence_transformers）。
# Task 561: 网关类进程（api_server 等）禁用本地降级——worker 失败曾把 BGE-M3
# 模型+torch 全家桶拉进 api_server（footprint 3.8GB）。设
# NEXUS_EMBED_LOCAL_FALLBACK=0 后 worker 失败直接降级 FTS（返回 None），
# 不再加载本地模型。默认 1 保持旧行为（CLI 直跑等场景仍可用本地降级）。
_EMBED_LOCAL_FALLBACK = os.environ.get("NEXUS_EMBED_LOCAL_FALLBACK", "1") == "1"
EMBED_SERVER_URL = os.environ.get(
    "NEXUS_EMBED_URL", "http://127.0.0.1:11436"
)
# 是否禁用 worker（worker 自身进程内必须禁用，否则自我递归调用）
_EMBED_WORKER_DISABLED = os.environ.get("NEXUS_EMBED_NO_WORKER") == "1"
# Task1604: 10→3。LOOP 多线并行时 fsevents 文档嵌入洪峰占用 MPS，查询编码
# 从空闲 0.2s 恶化到 2-3s+；10s 无预算让每次慢 encode 都全额吃到 /search 延迟。
# 3s 是「正常洪峰内可完成、超限快速降级 FTS」的平衡点（环境变量可调）。
_EMBED_WORKER_TIMEOUT = float(os.environ.get("NEXUS_EMBED_TIMEOUT", "3"))
# worker 探测失败后的冷却，避免每次 encode 都吃一次连接超时
_worker_down_until = 0.0
_WORKER_COOLDOWN = 30.0
# task 267 R5: worker 失败时先重试再进冷却（瞬时故障容错）
# Task1604: 2→1。连接拒绝类瞬时故障重试 1 次足够；对「已连接但慢」的请求
# 重试只会把延迟预算翻倍——慢响应不重试，超时即降级。
_EMBED_WORKER_RETRIES = 1  # 首次 + 重试 1 次 = 共 2 次尝试
_EMBED_WORKER_RETRY_DELAYS = [0.5]  # 秒

# Task 458: Reranker cross-encoder 精排（bge-reranker-v2-m3）
# 在 fusion sort 后、父文档去重前插入，对 top-pool 精排。
# worker 不可用时降级（用原融合分排序）。
RERANK_ENABLED = os.environ.get("NEXUS_RERANK_ENABLED", "1") != "0"
RERANK_SERVER_URL = os.environ.get("NEXUS_RERANK_URL", "http://127.0.0.1:11437")
# Task1604: 30→16。rerank 按 chunk=8 分块批推理，16 仍是 2 块（M4 MPS 实测
# 8doc≈1.35s、30doc≈5s）——16 与 8 同块数同延迟，但精排覆盖多一倍候选；
# 30（4 块）在串行批上把每次 /search 基线抬到 5s+，是本次 hang 的主因之一。
rerank_pool = int(os.environ.get("NEXUS_RERANK_POOL", "16"))
_rerank_down_until = 0.0
_rerank_next_probe = 0.0          # 2611269944：冷却期里的探测口（每 _RERANK_PROBE_INTERVAL 放一次）
_RERANK_COOLDOWN = 30.0

# === 2611269944：重排的「冷却只留给服务坏了」与「单次延迟压下来」 ===
# 旧行为（1604）：任何异常（含超时、含排队）都进 30 秒全局冷却 → 一次超时让之后 30 秒所有检索都不重排。
# 新口径：只有「服务坏了」（拒绝连接/连接被重置/5xx/健康检查失败）才进冷却；超时与「忙」只降级这一次。
_RERANK_PROBE_INTERVAL = float(os.environ.get("NEXUS_RERANK_PROBE_INTERVAL", "2"))
# 复现旧语义（任何失败都冷却）：只用于「改前」对照测量与回滚，缺省关。
_RERANK_LEGACY_COOLDOWN = os.environ.get("NEXUS_RERANK_LEGACY_COOLDOWN") == "1"
# 2611270096：连续超时熔断。超时「只降级这一次」在偶发时是对的；但工作进程一直不应答时，
# 每次检索都要白等一个完整的超时（3 秒）——机器满载那两天日志里 396 条降级就是这么来的。
# 连续到这个次数就按「服务坏了」走同样的短冷却（30 秒、每 2 秒放一次探测），探测通了立刻恢复。
_RERANK_TIMEOUT_STREAK_MAX = int(os.environ.get("NEXUS_RERANK_TIMEOUT_STREAK", "5"))
_rerank_timeout_streak = 0          # 连续超时次数（成功一次清零）
# 送给重排的文本长度（标题 + 正文前 N 字符）。**缺省 500 = 与改造前完全一致**（2611269950 主控裁定）。
# 想省时间可以设小（例如 300），但**有质量代价**：线上（服务端 max_len 512）实测 16 篇×300 字对 16 篇×500 字，
# 前 3 条重合中位 0.67。2611269944 里报的「截短零损失」是伪一致——那次两臂都被服务端截到 300，已纠正。
_RERANK_DOC_CHARS = int(os.environ.get("NEXUS_RERANK_DOC_CHARS", "500"))
# 候选池大小（2611269949 主控裁定）：**缺省恒为 rerank_pool（16 篇，与改造前一致）**。
# 为什么不做「按需要取」的缺省：没有带标注的集合能判断「少精排几篇」的好坏——重排的价值正是把
# 融合分排在后面的相关篇目捞进前 3；实测候选 16→10 会让约三分之一查询的前 3 条发生变化
# （正文 500→300 字符则是零损失）。想省时间的人显式打开：`NEXUS_RERANK_POOL_PER_TOP_K=N`
# （>0 才生效：候选 = clamp(top_k×N, MIN_POOL, rerank_pool)），这是**有质量代价**的选项。
_RERANK_POOL_PER_TOP_K = int(os.environ.get("NEXUS_RERANK_POOL_PER_TOP_K", "0"))
_RERANK_MIN_POOL = int(os.environ.get("NEXUS_RERANK_MIN_POOL", "4"))
# 「忙」的响应码（服务端锁等不到立刻回忙）+ Retry-After
_RERANK_BUSY_CODES = (429, 503)
# 可见性计数（进程内累计，只读快照给 rerank_stats()）
_RERANK_STATS = {"attempt": 0, "applied": 0, "degraded": 0, "timeout": 0,
                 "busy": 0, "broken": 0, "skipped_cooldown": 0, "skipped_disabled": 0}
_RERANK_LAST = {"reason": "", "ms": 0.0}
# Task1604: 2→0。rerank 是增值层（失败降级用原融合分，语义无损）；进程内锁
# 串行 + 洪峰排队时重试只会把延迟放大 3 倍。单次尝试超时即降级，30s 冷却
# 兜底持续故障（冷却期内直接跳过 rerank，零成本）。
_RERANK_RETRIES = 0
_RERANK_RETRY_DELAYS = [0.5]  # 保留列表结构（RETRIES=0 时不使用）
# Task1604: 30→3。16 文档批空闲 ~2.7s < 3s 正常完成；MPS 争用/排队超 3s
# 说明洪峰中，立即降级融合分保 /search 总延迟。
_RERANK_TIMEOUT = float(os.environ.get("NEXUS_RERANK_TIMEOUT", "3"))
# 防自我递归（rerank_server 内部不调 :11437）
_RERANK_DISABLED = os.environ.get("NEXUS_RERANK_NO_WORKER") == "1"

# Task1612 #244: search 的 PG 查询层预算（秒）。1604 应用层已把 embed 查询 3s/rerank 3s
# 封顶，但 PG 风暴期（舰队批量 DELETE/backfill 拖慢全表 SELECT）search SQL 段无预算——
# 1604 实测 15-22s 窗口。默认 5s（比应用层宽松：正常 recall <1s，风暴期单查询 >5s 即
# 说明撞上长锁等待，降级收益大于硬等）。毫秒值供 SET statement_timeout 用。
_SEARCH_PG_TIMEOUT_SEC = float(os.environ.get("NEXUS_SEARCH_PG_TIMEOUT", "5"))
_SEARCH_PG_TIMEOUT_MS = int(_SEARCH_PG_TIMEOUT_SEC * 1000)


class pg_statement_budget:
    """查询块级 statement_timeout 上下文（Task1612 #244）。

    SET statement_timeout 包住 search 的召回 SQL，finally RESET——
    - 块级而非会话级：同连接的写路径/annotate/后续 enrich 读不受预算约束
      （写查询不该被 5s 读预算误杀）；
    - 无跨线程竞态：api_server 每请求线程一个 SharedKnowledge（thread-local），
      连接线程独享，SET/RESET 只在自身线程可见；
    - 超时抛 psycopg2.errors.QueryCanceled（sqlstate 57014），调用方决定降级路径。
    """

    def __init__(self, conn, timeout_ms=_SEARCH_PG_TIMEOUT_MS):
        self._conn = conn
        self._timeout_ms = timeout_ms

    def __enter__(self):
        cur = self._conn.cursor()
        try:
            cur.execute("SET statement_timeout = %s", (self._timeout_ms,))
        finally:
            cur.close()
        return self

    def __exit__(self, exc_type, exc, tb):
        cur = self._conn.cursor()
        try:
            cur.execute("RESET statement_timeout")
        finally:
            cur.close()
        return False  # 异常照常传播

# Task 459: HyDE 假设文档改写（弱 query 向量召回增强）
# 智能触发：短 query <6字 / 术语词典未命中 / 含口语词。
# Task588: 默认关（hyde.py 单一真源，默认值翻转见彼处注释）；
# 双定义已消除——此处从 hyde 模块导入同一常量（hyde 无 search 依赖，无循环）。
# 失败/超时/provider 不可用 → fail-open 用 expand_query 向量（与无 HyDE 等价）
from nexusos_mem.hyde import HYDE_ENABLED  # noqa: E402  Task588: 单一真源导入


def _get_bge_m3():
    """懒加载 BGE-M3 模型（进程内单例）。

    Task 562: fp16 权重加载（内存 ~5.4G→~3G）。库内旧向量仍是 fp32 生成——
    cos 相似度层面 fp16 查询向量与 fp32 库向量混合检索兼容（质量验证
    task/562-model-fp16：20 词重合率 ≥95% 门槛已验证）。
    """
    global _BGE_M3_MODEL
    if _BGE_M3_MODEL is None:
        # 1636 活②(#20): transformers 4.57+ 的 processor 探测会对 hf.co 发一串
        # HEAD(*_preprocessor_config.json)——网络超时重试数分钟后报
        # Unrecognized processing class(本地缓存本无 processor 文件,BGE-M3 是
        # 纯 encoder)。HF_HUB_OFFLINE=1 让 hub 全离线直走本地缓存(秒级加载,
        # 已实证);setdefault 不覆盖显式要联网的调用方。
        import os as _os
        _os.environ.setdefault("HF_HUB_OFFLINE", "1")
        import torch
        from sentence_transformers import SentenceTransformer
        _BGE_M3_MODEL = SentenceTransformer(
            BGE_M3_NAME, local_files_only=True,
            model_kwargs={"dtype": torch.float16},
        )
    return _BGE_M3_MODEL


def _rerank_pool_size(top_k: int) -> int:
    """候选池大小。**缺省恒为 `rerank_pool`（16 篇，与改造前完全一致）**（2611269949 主控裁定）。

    `NEXUS_RERANK_POOL_PER_TOP_K=N`（N>0）才「按需要取」：候选 = clamp(top_k×N, MIN_POOL, rerank_pool)。
    那是**省时间的选项、有质量代价**——候选 16→10 时约三分之一查询的前 3 条会变（2611269944 量）；
    正文 500→300 字符**同样不是零损失**（2611269949 在线上重测：前 3 重合中位 0.67，
    2611269944 里那次「完全一致」是两臂都被服务端截到 300 的伪一致）。见 pool-default-check.md。
    """
    if _RERANK_POOL_PER_TOP_K <= 0:
        return max(1, int(rerank_pool))          # 缺省：恒 16（不看 top_k）
    want = max(int(top_k) * _RERANK_POOL_PER_TOP_K, _RERANK_MIN_POOL)
    return max(1, min(int(rerank_pool), want))


def rerank_stats() -> dict:
    """2611269944：重排的累计计数（只读快照，给可见性与排查用）。"""
    return dict(_RERANK_STATS, cooldown_remaining=round(max(0.0, _rerank_down_until - time.time()), 1),
                last=dict(_RERANK_LAST), doc_chars=_RERANK_DOC_CHARS,
                legacy_cooldown=_RERANK_LEGACY_COOLDOWN, pool_cap=rerank_pool)


def _rerank_classify(exc) -> tuple:
    """把一次失败分成「服务坏了」与「这一次不行」两类。返回 (kind, detail)。

    - broken：拒绝连接 / 连接被重置 / 5xx / 其它未知错误 —— 只有这类才进全局冷却
    - timeout：本机超时（服务可能只是忙/慢）—— 只降级这一次
    - busy：服务端明确回「忙」（429/503，带 Retry-After）—— 只降级这一次
    「未知错误」算 broken 是保守选择：宁可短暂少做重排，也不要在坏掉的服务上反复排队（且会留下日志）。
    """
    import socket
    import urllib.error
    if isinstance(exc, urllib.error.HTTPError):
        if exc.code in _RERANK_BUSY_CODES:
            return "busy", f"HTTP {exc.code}"
        return "broken", f"HTTP {exc.code}"
    if isinstance(exc, (socket.timeout, TimeoutError)):
        return "timeout", type(exc).__name__
    if isinstance(exc, urllib.error.URLError):
        reason = getattr(exc, "reason", None)
        if isinstance(reason, (socket.timeout, TimeoutError)):
            return "timeout", f"URLError({type(reason).__name__})"
        if isinstance(reason, (ConnectionRefusedError, ConnectionResetError, ConnectionAbortedError)):
            return "broken", f"URLError({type(reason).__name__})"
        return "broken", f"URLError({type(reason).__name__ if reason else 'unknown'})"
    if isinstance(exc, (ConnectionRefusedError, ConnectionResetError, ConnectionAbortedError)):
        return "broken", type(exc).__name__
    return "broken", type(exc).__name__


def _rerank_via_worker(query: str, pool: list, meta: Optional[dict] = None) -> Optional[list]:
    """Task 458 / 2611269944：调 :11437 rerank worker 精排 pool（list of row dict）。

    失败返回 None（降级用原融合分）。2611269944 的三处改变：
      ① **冷却只留给「服务坏了」**：只有拒绝连接 / 连接重置 / 5xx 才进 30s 冷却；
         超时与「忙」（429/503）只让这一次降级，不连坐（`_RERANK_LEGACY_COOLDOWN=1` 可复现旧语义）。
      ② **冷却期留探测口**：每 `_RERANK_PROBE_INTERVAL` 秒放一次请求出去，服务好了立刻恢复重排，
         不把 30 秒变成硬等待。
      ③ **文本按 `_RERANK_DOC_CHARS` 截短**（候选池大小由调用方按 top_k 取）。
    `meta`（可选）收集本次的情况：applied / reason / ms / pool / doc_chars —— 给调用方回填 explain。
    """
    global _rerank_down_until, _rerank_next_probe, _rerank_timeout_streak
    if meta is None:
        meta = {}
    meta.update({"applied": False, "reason": "not_attempted", "ms": 0.0,
                 "pool": len(pool or []), "doc_chars": _RERANK_DOC_CHARS})
    if _RERANK_DISABLED or not RERANK_ENABLED:
        _RERANK_STATS["skipped_disabled"] += 1
        meta["reason"] = "disabled"
        return None
    if not pool:
        meta["reason"] = "empty_pool"
        return None
    now = time.time()
    if now < _rerank_down_until:
        # 冷却中：只有探测口到点才放行一次，其余直接降级（记「冷却中」这个原因）
        if now < _rerank_next_probe:
            _RERANK_STATS["skipped_cooldown"] += 1
            meta["reason"] = "cooldown"
            return None
        _rerank_next_probe = now + _RERANK_PROBE_INTERVAL
        meta["probe"] = True

    documents = [
        (str(row.get("title", "")) + " " + str(row.get("content", ""))[:_RERANK_DOC_CHARS]).strip()
        for row in pool
    ]
    _RERANK_STATS["attempt"] += 1
    t0 = time.time()
    try:
        import json
        import urllib.request
        req = urllib.request.Request(
            f"{RERANK_SERVER_URL}/rerank",
            data=json.dumps(
                {"query": query, "documents": documents, "top_n": len(pool)},
                ensure_ascii=False,
            ).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=_RERANK_TIMEOUT) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        results = payload.get("results")
        if results and isinstance(results, list):
            out = []
            for r in results:
                idx = r.get("index", -1)
                if not (0 <= idx < len(pool)):
                    continue
                pool[idx]["_rerank_score"] = max(
                    0.0, min(1.0, float(r.get("score", 0.0) or 0.0)))
                out.append(pool[idx])
            if not out:
                _RERANK_STATS["degraded"] += 1
                meta["reason"] = "empty_response"
                return None
            _RERANK_STATS["applied"] += 1
            _rerank_down_until = 0.0          # 成功即解除冷却（探测口通了就恢复）
            _rerank_timeout_streak = 0     # 成功一次，连续超时就重新数
            meta["applied"] = True
            meta["reason"] = "ok"
            meta["ms"] = round((time.time() - t0) * 1000, 1)
            _RERANK_LAST.update({"reason": "ok", "ms": meta["ms"]})
            return out
        _RERANK_STATS["degraded"] += 1
        meta["reason"] = "empty_response"
        return None
    except Exception as e:  # noqa: BLE001 — 重排是增值层，任何失败都只能降级，不能影响检索
        kind, detail = _rerank_classify(e)
        if kind == "timeout":
            _rerank_timeout_streak += 1
            if _rerank_timeout_streak >= _RERANK_TIMEOUT_STREAK_MAX:
                # 连续超时到上限：当作服务坏了——进短冷却，不再让每次检索都白等一个超时
                _rerank_down_until = time.time() + _RERANK_COOLDOWN
                _rerank_next_probe = time.time() + _RERANK_PROBE_INTERVAL
                print(f"[WARN] rerank worker 连续 {_rerank_timeout_streak} 次超时，"
                      f"进{_RERANK_COOLDOWN:.0f}s冷却（冷却中每{_RERANK_PROBE_INTERVAL:.0f}s放一次探测）",
                      flush=True)
                return None
        else:
            _rerank_timeout_streak = 0     # 别的失败不并入「连续超时」
        meta["ms"] = round((time.time() - t0) * 1000, 1)
        meta["reason"] = kind
        meta["detail"] = detail
        _RERANK_LAST.update({"reason": kind, "ms": meta["ms"]})
        _RERANK_STATS[kind] = _RERANK_STATS.get(kind, 0) + 1
        _RERANK_STATS["degraded"] += 1
        # 旧语义（测量/回滚用）：任何失败都冷却
        if _RERANK_LEGACY_COOLDOWN or kind == "broken":
            _rerank_down_until = time.time() + _RERANK_COOLDOWN
            _rerank_next_probe = time.time() + _RERANK_PROBE_INTERVAL
            print(f"[WARN] rerank worker 不可用（{kind}: {detail}），"
                  f"进{_RERANK_COOLDOWN:.0f}s冷却（冷却中每{_RERANK_PROBE_INTERVAL:.0f}s放一次探测）",
                  flush=True)
        else:
            print(f"[WARN] rerank worker 本次降级（{kind}: {detail}），不冷却（冷却只留给服务坏了）",
                  flush=True)
        return None


def _encode_via_worker(text: str) -> Optional[list]:
    """尝试通过常驻 embed worker 编码。不可用返回 None（触发本地降级）。

    task 267 R5: worker 失败时先重试（瞬时故障容错），全失败才进冷却。
    只在网络/超时类异常重试；worker 响应正常但无 vectors（服务逻辑问题）不重试。
    """
    global _worker_down_until
    import time
    if _EMBED_WORKER_DISABLED or time.time() < _worker_down_until:
        return None
    last_err = None
    for attempt in range(_EMBED_WORKER_RETRIES + 1):
        try:
            import json
            import urllib.request
            req = urllib.request.Request(
                f"{EMBED_SERVER_URL}/embed",
                data=json.dumps({"text": text}, ensure_ascii=False).encode("utf-8"),
                headers={"Content-Type": "application/json"},
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=_EMBED_WORKER_TIMEOUT) as resp:
                payload = json.loads(resp.read().decode("utf-8"))
            vecs = payload.get("vectors")
            if vecs and isinstance(vecs, list):
                return vecs[0]
            # worker 响应正常但无 vectors（服务逻辑问题）→ 不重试
            return None
        except Exception as e:
            # 网络/超时类异常 → 重试
            last_err = e
            if attempt < _EMBED_WORKER_RETRIES:
                time.sleep(_EMBED_WORKER_RETRY_DELAYS[attempt])
                continue
    # 全部重试失败 → 进冷却 + 告警（task 267 R5: 静默失败可见化）
    _worker_down_until = time.time() + _WORKER_COOLDOWN
    print(f"[WARN] embed worker {_EMBED_WORKER_RETRIES + 1}次重试全失败，"
          f"进{_WORKER_COOLDOWN}s冷却: {last_err}", flush=True)
    return None


def encode_query(text: str) -> Optional[list]:
    """把查询文本编码为 BGE-M3 归一化向量。失败返回 None。

    路径: 常驻 worker(HTTP) → 进程内本地模型 → None(降级 FTS)。
    向量口径三条路径一致(normalize_embeddings=True, 1024 维)。
    Task 561: NEXUS_EMBED_LOCAL_FALLBACK=0 时跳过本地模型（网关进程防 torch 载入）。
    """
    vec = _encode_via_worker(text)
    if vec is not None:
        return vec
    if not _EMBED_LOCAL_FALLBACK:
        print("[WARN] embed worker 不可用且本地降级已禁用(NEXUS_EMBED_LOCAL_FALLBACK=0)，降级 FTS",
              flush=True)
        return None
    try:
        model = _get_bge_m3()
        v = model.encode(text, normalize_embeddings=True)
        return v.tolist()
    except Exception as e:
        print(f"[WARN] BGE-M3 encode 失败（worker 与本地均不可用），降级 FTS: {e}",
              flush=True)
        return None
# P3-2: Query Expansion 术语词典（中英混合技术术语同义词）
# Task 282 P2-4: _TERM_DICT 外置到 config/term_dict.yaml（原 16 个术语硬编码）
def _load_term_dict():
    """从 config/term_dict.yaml 加载术语词典，失败降级空字典。"""
    cfg = Path(__file__).parent / "config" / "term_dict.yaml"
    if cfg.exists():
        try:
            import yaml
            return yaml.safe_load(cfg.read_text(encoding="utf-8")) or {}
        except Exception:
            pass
    return {}

_TERM_DICT = _load_term_dict()


def expand_query(query: str) -> str:
    """P3-2: 查询扩展 — 用术语词典增强中英混合查询。

    拆分查询词，对每个词在术语词典里找同义词/扩展词，
    拼接成增强查询返回。不改变原始查询的语义方向。
    """
    query_lower = query.lower()
    expansions = []
    for term, synonyms in _TERM_DICT.items():
        if term in query_lower:
            # str() 兜底：term_dict.yaml 的纯数字值会被 YAML 解析成 int，
            # 不转直接 join 会撞 TypeError（2026-07-30 503 事故：callback 的 19999）
            expansions.extend(str(s) for s in synonyms[:2])
    if expansions:
        return query + " " + " ".join(expansions[:6])  # 最多扩展6个词
    return query


def has_pgvector_embeddings(conn) -> bool:
    """检查 knowledge 表是否已有 embedding 数据（决定走 pgvector 还是旧路）。

    Task 379: 本函数接收外部 conn（连接所有权归调用方）。为防调用方传非 autocommit
    连接致只读 SELECT 泄漏 idle in transaction,入口做 autocommit 保形:非 autocommit
    时临时切 True,finally 恢复原值。生产调用方 shared.search 已走 _get_read_conn,
    此保形是防御未来误用。
    """
    _ac = getattr(conn, "autocommit", False)
    _needs_restore = (not _ac)
    if _needs_restore:
        try:
            conn.autocommit = True
        except Exception:
            _needs_restore = False
    try:
        try:
            cur = conn.cursor()
            cur.execute("SELECT EXISTS (SELECT 1 FROM knowledge WHERE embedding IS NOT NULL LIMIT 1)")
            return cur.fetchone()[0]
        except Exception:
            return False
        finally:
            try:
                cur.close()
            except Exception:
                pass
    finally:
        if _needs_restore:
            try:
                conn.autocommit = _ac
            except Exception:
                pass


def parent_path(path: Optional[str], row_id=None) -> str:
    """取 chunk 的父文档标识：剥掉尾部 #cN（P1-4 分块）。

    无 path 的结构化知识以 id 为独立父（互不去重）。
    """
    if path:
        return re.sub(r"#c\d+$", "", path)
    return f"id:{row_id}"


def _make_snippet(content: Any, query: str, width: int = 60) -> str:
    """生成匹配片段：定位查询词在 content 中的位置，取前后各 width 字符。

    content 为 None/空时返回空串；查询词未命中时返回 content 前 150 字符。
    （task 253 follow-up: 三小弟审计问题3 — 缺 snippet 预览）
    """
    content_str = str(content or "")
    if not content_str:
        return ""
    low = content_str.lower()
    pos = low.find(query.lower())
    if pos < 0:
        # 整句未命中时退一步：找第一个查询词的子串
        for word in query.split():
            pos = low.find(word.lower())
            if pos >= 0:
                break
    if pos < 0:
        return content_str[:150] + ("..." if len(content_str) > 150 else "")
    start = max(0, pos - width)
    end = min(len(content_str), pos + len(query) + width)
    return (
        ("..." if start > 0 else "")
        + content_str[start:end]
        + ("..." if end < len(content_str) else "")
    )

# 1401-d5a T2：知识类型先验系数（设计定值，详见融合打分段注释）。document 压制
# 幅度保守（0.85 非埋没），经验内核五类上浮 1.25；verification/memory 中性 1.0。
_TYPE_PRIOR = {
    "experience": 1.25, "pitfall": 1.25, "counterexample": 1.25,
    "finding": 1.25, "decision": 1.25,
    "document": 0.85,
    "verification": 1.0, "memory": 1.0, "tacit": 1.0, "uncertainty": 1.0,
}


def exclude_failed_condition(include_failed: bool = False) -> str:
    """2611230871: 已判失败的经验默认不返回（截断前的候选条件）。
    include_failed=True（排查用）时返回空串=不排除。"""
    return "" if include_failed else " AND COALESCE(outcome, '') <> 'failed'"


_CALIBRATION_EPS = 1e-6


def shift_by_weight(score: float, weight: float) -> float:
    """把校准权重按对数几率平移进检索分。

    为什么不用乘法：融合分已经夹在 [0, 1] 里，乘完还得夹回去，高分段会被夹成同一个
    1.0、失去区分度。对数几率平移严格单调，结果恒在 (0, 1) 开区间，权重等于 1.0 时
    分数不变；权重小于 1.0 把分数往下推，大于 1.0 往上推。分数先夹进开区间，
    因为 0 和 1 的对数几率是无穷大；权重本身不设上限。
    """
    s = min(1.0 - _CALIBRATION_EPS, max(_CALIBRATION_EPS, float(score)))
    w = max(_CALIBRATION_EPS, float(weight))
    return 1.0 / (1.0 + math.exp(-(math.log(s / (1.0 - s)) + math.log(w))))


def _weight_is_absent(raw) -> bool:
    """权重字段缺失或是空值才算没带：0.0 不算，它是实实在在的权重。"""
    return raw is None or raw == ""


def calibration_weight_of(row: dict) -> float:
    """读一条候选的校准权重：字段缺失或是空值才按 1.0 算，0.0 就是 0.0。

    为什么不写成 `or 1.0`：那样 0.0 会被当成缺失换成 1.0，最强的否定信号就看不见了（红队第三轮 A3）。
    为什么解析不了也不抛错：真实库里这一列是数值，但替身连接与图扩展路径上的行来自别的表，
    一条坏数据不该让整次检索报错（红队第四轮甲）；按缺失算，留一条带编号的告警（任务 2612072065）。
    """
    raw = row.get("calibration_weight")
    if _weight_is_absent(raw):
        return 1.0
    try:
        return float(raw)
    except (TypeError, ValueError, OverflowError):
        logger.warning("[2612072065] 候选 %s 的校准权重 %r 不是数值，按缺失算（1.0）", row.get("id"), raw)
        return 1.0


def shifted_score(base: float, weight: float) -> float:
    """按权重平移一次之后的四位小数分数；权重等于 1.0 时就是校准前分数本身。"""
    if weight == 1.0:
        return round(base, 4)
    return round(shift_by_weight(base, weight), 4)


def apply_calibration(row: dict) -> None:
    """给一条候选做一次校准平移，并留下校准前的分数与所用权重。

    调用方保证每条结果在整条链路上只经过这里一次：融合分算出后、重排分数替换融合分后、
    降级检索返回后。权重用召回时带进来的 calibration_weight，缺了按 1.0 算；
    0.0 照常平移，行上仍然留着 0.0，置信标签看得到它。
    """
    base = float(row.get("final_score", 0.0) or 0.0)
    weight = calibration_weight_of(row)
    row["pre_calibration_score"] = round(base, 4)
    row["calibration_weight"] = weight
    if weight != 1.0:
        row["final_score"] = round(shift_by_weight(base, weight), 4)
        row["rank"] = row["final_score"]


def _merge_reranked(reranked: list, pool: list, results: list, pool_cap: int, meta: dict) -> list:
    """重排过的行、池里没被重排服务返回的行、池外尾部，依次拼成新的结果序列。

    为什么：重排服务只回池的一部分时，只拼「重排过的行 + 池外尾部」会把池里没回的候选整批丢掉，
    召回结果静默变少（红队第三轮 A1）。没回的行按融合期的原顺序接在重排过的行后面、池外尾部的前面，
    保留融合分并在说明里写明没有重排分；条数记进重排元信息的 missing_from_rerank，让这种形态可见。

    为什么先按池过滤：重排服务是外部服务，回了池里没有的编号、或把同一编号回了几遍，
    这些行的来源、内容、分数都无从核对（红队第四轮甲）。编号不在池里的丢掉，重复的只留服务先回的那条；
    丢了几条、重复了几条记进重排元信息的 outside_pool_from_rerank 与 duplicates_from_rerank。
    这两个键只在出现时才写：服务正常时元信息与结果和过滤之前一个字不差（任务 2612072065）。
    """
    pool_ids = {row.get("id") for row in pool}
    kept, seen = [], set()
    outside = duplicates = 0
    for row in reranked:
        row_id = row.get("id")
        if row_id not in pool_ids:
            outside += 1
        elif row_id in seen:
            duplicates += 1
        else:
            seen.add(row_id)
            kept.append(row)
    if outside:
        meta["outside_pool_from_rerank"] = outside
    if duplicates:
        meta["duplicates_from_rerank"] = duplicates
    kept.sort(key=lambda x: float(x.get("final_score", 0.0) or 0.0), reverse=True)
    missing = [row for row in pool if row.get("id") not in seen]
    for row in missing:
        row.pop("_rerank_score", None)
        explain = row.get("explain")
        if not isinstance(explain, dict):
            explain = {}
        explain["rank_method"] = "weighted_fusion_v3+rerank_missing"
        row["explain"] = explain
    meta["missing_from_rerank"] = len(missing)
    return kept + missing + results[pool_cap:]


def _promoted_row(old_row: dict, new_version: dict, query: str) -> dict:
    """图扩展上浮的新版行：分数取被取代旧条的校准前分数，权重取新版自己的，按这个权重平移一次。

    为什么不用旧条校准后的分：那是按旧条的权重平移过的，新版自己的权重就全链一次都没用上，
    低权重的新版会挂着高分上浮（红队第三轮 A5）。新版没带权重时才沿用旧条的。
    """
    promoted = dict(new_version)
    pre = old_row.get("pre_calibration_score")
    if pre is None:
        pre = float(old_row.get("final_score", 0.0) or 0.0)
    weight_from = "new_version"
    if _weight_is_absent(promoted.get("calibration_weight")):
        weight_from = "superseded_row"
        promoted["calibration_weight"] = calibration_weight_of(old_row)
    weight = calibration_weight_of(promoted)
    promoted["vec_score"] = 0.0
    promoted["fts_score"] = 0.0
    promoted["pre_calibration_score"] = round(float(pre), 4)
    promoted["calibration_weight"] = weight
    promoted["final_score"] = shifted_score(float(pre), weight)
    promoted["rank"] = promoted["final_score"]
    promoted["source"] = "graph_promote"
    promoted["snippet"] = _make_snippet(promoted.get("content", ""), query)
    promoted["promoted_via_supersedes"] = {"from_id": old_row["id"]}
    promoted["explain"] = {
        "rank_method": "graph_promote_v2",
        "promoted_from": old_row["id"],
        "pre_calibration_score_from": "superseded_row",
        "calibration_weight_from": weight_from,
    }
    return promoted


def _insert_by_final_score(rows: list, new_row: dict) -> None:
    """把一行插进按 final_score 降序的列表里它该在的位置。

    停在第一条分数不大于它的行之前：分数不低于被取代的旧条时排在旧条前面（上浮的本义），
    低于旧条时顺延到后面的行之间。列表本身应当是降序的。
    """
    score = float(new_row["final_score"])
    for index, row in enumerate(rows):
        if float(row.get("final_score", 0.0) or 0.0) <= score:
            rows.insert(index, new_row)
            return
    rows.append(new_row)


def pgvector_search(
    conn,
    query: str,
    top_k: int = 5,
    knowledge_type: Optional[str] = None,
    project: Optional[str] = None,
    tag: Optional[str] = None,
    vec_weight: float = 0.7,
    fts_weight: float = 0.3,
    recall_mult: int = 3,
    offset: int = 0,
    core_only: bool = False,
    pool: str = "all",
    decay_override: Optional[float] = None,
    lexical_only: bool = False,
    graph_expand: bool = False,
    graph_mode: str = "annotate",
    readmodel: bool = False,
    include_semantic: bool = False,
    include_failed: bool = False,
) -> List[dict]:
    """task 253 P1-3: 真·混合检索（向量 ∪ FTS 并集融合 + 父文档去重）。

    此前实现是"向量召回后 FTS 重排"：字面精确但语义远的文档进不了向量召回集，
    FTS 只能在向量候选内重排、救不回来（逆向项目 CMD:2/5698 这类精确 token 尤甚）。
    现改为两路独立召回后并集：
        1. 向量路：BGE-M3 编码 → HNSW 召回 top_k*recall_mult
        2. FTS 路：pg_fts_search（FTS + ILIKE）召回 top_k*recall_mult
        3. 按 id 合并，缺失的分数记 0，final = vec_w*vec + fts_w*fts
        4. 父文档去重（P1-4 chunk 折叠到最高分那块），截断 top_k

    Args:
        query: 自然语言查询
        top_k: 最终返回数
        knowledge_type/project/tag: 可选过滤
        vec_weight/fts_weight: 混合权重
        recall_mult: 每路召回倍数
        graph_expand: task 1455 一跳扩展开关。False（默认）= 行为与本任务前
            逐字节一致（生产零变化）。True = 放宽召回层 superseded 过滤
            ——已被取代的旧经验重新可被召回（deprecated 探针照旧过滤，
            因为 superseded 是"版本链还有后继"而 deprecated 是"这条已死"，
            语义不同），命中后沿 knowledge_relation 边表一跳附新版指引。
        graph_mode: graph_expand=True 时的新版处理方式。
            "annotate"（默认保守）= 旧条只附 superseded_by_new 标注，
            结果序列不动。 "promote" = 新版一跳上浮插到旧条位置前
            （用户该看的是新版，旧条顺延一位保演进痕迹）。

    Returns:
        [{"id","title","content",...,"vec_score","fts_score","final_score","source"}, ...]
        source: "vec+fts" | "vec" | "fts"

    Task 379: 本函数接收外部 conn（连接所有权归调用方）。为防调用方传非 autocommit
    连接致只读 SELECT 泄漏,入口做 autocommit 保形:非 autocommit 时临时切 True,
    正常返回路径恢复原值。生产调用方 shared.search 已走 _get_read_conn(True),
    保形不切换;异常路径靠下次 _get_conn 入口强制复位 False 兜底。
    """
    _379_ac = getattr(conn, "autocommit", False)
    _379_restore = (not _379_ac)
    if _379_restore:
        try:
            conn.autocommit = True
        except Exception:
            _379_restore = False
    recall = max(top_k * recall_mult, 20)
    # 1401-d5c 消融调试口（只读实验用，默认参数=生产行为不变，验收第 2 条对照硬卡）：
    #   decay_override: 非 None 时强制 decay_mult 用该值（b 轮传 1.0=去时间衰减），
    #     为什么留调试口——H1/H2 争议（语义距离 vs 时间衰减）需消融法裁定，直接改
    #     生产常量跑实验=改一次测一次不可复现，override 参数让三轮实验同一代码基线。
    #   lexical_only: True 时跳过向量召回（query_vec 置 None → 向量路不跑、FTS 独有
    #     命中不回填向量分）——c 轮纯词面匹配，消融"语义检索"的贡献。
    if lexical_only:
        query_vec = None  # c 轮纯词面：向量路整体跳过（下方 recall 段判 None 不跑）
    else:
        # P3-2: 查询扩展增强向量召回（FTS 仍用原始 query 做 ILIKE 精确匹配）
        expanded = expand_query(query)
        # ---- Task 459: HyDE 假设文档改写（弱 query 向量召回增强）----
        # 仅对短/口语/术语未命中的 query 触发，假设文档替代 expand_query 结果编码
        # 失败/超时/provider 不可用 → fail-open 用 expanded（与无 HyDE 等价）
        # 注意：FTS 路（下方 cur.execute fts sql）仍用原始 query，保精确 token 匹配
        hypoth = None
        _hyde_used = False
        if HYDE_ENABLED:
            try:
                from nexusos_mem import hyde as _hyde_mod
                if _hyde_mod.should_hyde(query, term_dict_hit=(expanded != query)):
                    hypoth = _hyde_mod.generate_hypothetical(query)
                    if hypoth:
                        _hyde_used = True
            except Exception as _e:
                print(f"[WARN] HyDE 模块异常（降级）: {_e}", flush=True)
        query_vec = encode_query(hypoth if hypoth else expanded)

    where_extra = ""
    params_extra = []
    if knowledge_type:
        where_extra += " AND knowledge_type = %s"
        params_extra.append(knowledge_type)
    if project:
        where_extra += " AND project = %s"
        params_extra.append(project)
    if tag:
        where_extra += " AND %s = ANY(tags)"
        params_extra.append(tag)
    if core_only:
        where_extra += " AND knowledge_type IN ('experience','finding','decision','pitfall')"

    # 1401-d5a T2 分池：pool=experience 只搜经验内核（experience/pitfall/
    # counterexample/finding/decision 五类——D5 设计稿块1「活知识」口径）；
    # pool=document 只搜导入切片；all=默认混排（加权后）。与 core_only 的区别：
    # core_only 是旧 core 四类（无 counterexample），保留不动；pool 是新契约参数。
    if pool == "experience":
        where_extra += (" AND knowledge_type IN ('experience','pitfall',"
                        "'counterexample','finding','decision')")
    elif pool == "document":
        where_extra += " AND knowledge_type = 'document'"
    _where_failed = exclude_failed_condition(include_failed)
    where_extra += _where_failed

    merged: dict = {}

    # task 1455: graph_expand=True 时放宽 superseded 过滤——旧版重新可召回
    # （否则被取代的条目永远进不了候选，"命中旧条附新版指引"无从触发）。
    # deprecated（探针/垃圾）过滤两种模式都保留：死了就是死了，版本链才可回溯。
    _sup_filter = "" if graph_expand else " AND superseded_by IS NULL"

    # ---- 向量路 ----
    if query_vec is not None:
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        sql = f"""
            SELECT id, title, content, source_agent, tags, project, task_id,
                   knowledge_type, shadow_code, confidence, created, path,
                   context_coord, outcome, ref_count, updated,
                   COALESCE(calibration_weight, 1.0) AS calibration_weight,
                   1 - (embedding <=> %s::vector) AS vec_score
            FROM knowledge
            WHERE embedding IS NOT NULL{_sup_filter} AND COALESCE(deprecated, FALSE) = FALSE{where_extra}
            ORDER BY embedding <=> %s::vector
            LIMIT %s
        """
        cur.execute(sql, [query_vec] + params_extra + [query_vec, recall])
        for r in cur.fetchall():
            row = dict(r)
            row["vec_score"] = max(0.0, float(row.pop("vec_score", 0.0) or 0.0))
            row["fts_score"] = 0.0
            merged[row["id"]] = row
        cur.close()

    # ---- FTS 路（独立召回，把纯关键词命中拉进候选集）----
    fts_rows = pg_fts_search(
        conn, query, top_k=recall,
        knowledge_type=knowledge_type, project=project, tag=tag,
        core_only=core_only, pool=pool,
        graph_expand=graph_expand,
    )
    for r in fts_rows:
        fts_s = max(0.0, min(1.0, float(r.get("rank", 0.0) or 0.0)))
        if r["id"] in merged:
            merged[r["id"]]["fts_score"] = fts_s
        else:
            r["vec_score"] = 0.0
            r["fts_score"] = fts_s
            merged[r["id"]] = r

    # ---- 给 FTS 独有命中回填向量分 ----
    # 不回填的话 FTS-only 行 final=0.3*0.5=0.15，永远排在 20 个泛化向量候选
    # (~0.4+)之后，"并集"名存实亡。回填后精确 token 命中若语义也贴近会自然置顶。
    if query_vec is not None:
        need_vec = [rid for rid, row in merged.items() if row["vec_score"] == 0.0]
        if need_vec:
            cur = conn.cursor()
            cur.execute(
                "SELECT id, 1 - (embedding <=> %s::vector) FROM knowledge "
                "WHERE id = ANY(%s) AND embedding IS NOT NULL",
                (query_vec, need_vec),
            )
            for rid, vs in cur.fetchall():
                merged[rid]["vec_score"] = max(0.0, float(vs or 0.0))
            cur.close()

    # ---- 融合打分 ----
    # 注意：confidence 不参与融合打分（Task 257 证伪 σ 不可解，硬分档 artifact），
    # 仅保留在 SELECT 返回体做向后兼容（L265/L440），LLM 不应据此判断可信度。
    # 见 task/257-catd-prototype/output/report.md。
    # Task616: 候选集内 ref_count 最大值（对数归一分母）——打分前一次聚合
    _ref_count_max = max((int(r.get("ref_count") or 0) for r in merged.values()), default=0)

    results = []
    for row in merged.values():
        vec_s = row.get("vec_score", 0.0)
        fts_s = row.get("fts_score", 0.0)
        # FTS是主要命中源时加权提升（精确token场景，task 253 follow-up: 问题4）
        if fts_s > 0 and fts_s >= vec_s:
            effective_vec_weight = 0.5  # 从默认0.7/0.3调到0.5/0.5
            effective_fts_weight = 0.5
        else:
            effective_vec_weight = vec_weight
            effective_fts_weight = fts_weight
        final = effective_vec_weight * vec_s + effective_fts_weight * fts_s
        # P3-1: 知识质量加权 — 核心经验 > 上下文文档（boost 不改 vec/fts 原始分）
        # Task 355 审计：此 additive boost 已等效 type_boost。实测搜"链路验证"
        # 在 document:experience=22257:294 悬殊比例下 experience 仍包揽 top3（score 0.83/0.78/0.75）。
        # 不再加 multiplicative type_boost（会叠加过度：0.8→+0.15→0.95→×1.15→1.0 饱和）。
        # 本任务唯一调整：uncertainty 0.0→0.10（任务书 §5 HIGH_VALUE_TYPES 含 uncertainty，
        # 原代码漏加，与 finding/pitfall 对齐）。
        _ktype = row.get("knowledge_type", "document")
        _quality_boost = {"experience": 0.15, "finding": 0.10, "decision": 0.12,
                          "pitfall": 0.10, "document": 0.0, "tacit": 0.05,
                          "uncertainty": 0.10}
        # shadow_code 层级加成：A→L0(+0.15 核心约束最高优先) B→L1(+0.10)
        # C→L2(+0.05) D/E/...(L3+)不加成。与 quality_boost 叠加（NULL 行不加成）
        _shadow_code = row.get("shadow_code")
        _shadow_layer_boost = 0.0
        if _shadow_code:
            _shadow_layer_boost = {"A": 0.15, "B": 0.10, "C": 0.05}.get(
                str(_shadow_code)[0].upper(), 0.0)
        # Task387 Part C: outcome 历史战绩加权（认知闭环收紧）
        # success→+0.10(被验证有效,提升), partial→0.0(中性), failed→-0.15(被证伪,降权)
        # 与 quality_boost/shadow_layer_boost 叠加。NULL(未记录)不加成(中性)。
        _outcome_boost = {"success": 0.10, "partial": 0.0, "failed": -0.15}.get(row.get("outcome"), 0.0)
        # Task616 ref_count 维度（v3 w2=0.25 起点调和）：对数归一防大数独大
        # log(1+n)/log(1+max)——n=0→0，n=max→1，n=3（当前实测 max）→1.0。
        # 实测分布 max=3/avg=0.002（38/25699 有引用），乘 w2=0.25 后满配 +0.25
        # 会淹没其他维度（vec/fts 主分 0~1），调和：权重降 0.25→0.10（区分度保留，
        # 与 outcome/quality boost 同量级；v3 原权基于假想 ref_count 上百的分布，
        # 实际冷启动数据下 0.25 过重——T616 论证，样本量上来后可回调）。
        _ref_n = int(row.get("ref_count") or 0)
        _ref_max = max(int(_ref_count_max or 0), 1)  # 候选集内最大引用数（打分前聚合）
        _ref_boost = 0.10 * (math.log1p(_ref_n) / math.log1p(_ref_max)) if _ref_n > 0 else 0.0
        # Task616 decay 维度（v3 w3）：半衰 90 天乘性衰减——老未更新条目整体降权。
        # 乘性（非 additive）：保序语义下压低绝对分，与 boost 系不叠加饱和。
        # updated 空（无时间戳）按 created 兜底，两者皆无 → 不衰减（保守）。
        _updated_raw = row.get("updated") or row.get("created")
        _decay_mult = 1.0
        if _updated_raw is not None:
            try:
                from datetime import timezone as _tz
                _u = _updated_raw
                if hasattr(_u, "tzinfo") and _u.tzinfo is None:
                    _u = _u.replace(tzinfo=_tz.utc)
                _days = max(0.0, (datetime.now(timezone.utc) - _u).total_seconds() / 86400.0)
                _decay_mult = 0.5 ** (_days / 90.0)
            except Exception:
                _decay_mult = 1.0
        # 1401-d5c 消融口：decay_override 非 None 时强制覆盖（b 轮传 1.0=去衰减）。
        # 只影响本次调用的内存计算，不触碰任何存储/生产默认——验收第 2 条对照硬卡。
        if decay_override is not None:
            _decay_mult = float(decay_override)
        final = min(1.0, max(0.0,
            (final + _quality_boost.get(_ktype, 0.0) + _shadow_layer_boost
             + _outcome_boost + _ref_boost) * _decay_mult))
        # 1401-d5a T2 type_prior：知识类型先验——独立【乘法】项，与上方 additive
        # 的 quality_boost 完全分开（MEM#30837 禁二次叠加：boost 已等效 type 加权，
        # 再叠乘会过度饱和）。为什么是 1.25/0.85：42k 混池 document 占 91.5%，无先验
        # 时 document 切片靠词面重叠常挤进 top3（基准集 10 查实测 2 次无关切片高位）；
        # 1.25 保守幅度让真相关经验上浮一档、0.85 只压不埋（R1 反例：真相关 document
        # 仍可命中——基准集含 2 个 document 型查询回归监控）。系数为设计定值
        # （D5 设计稿块1），调整需 need_decision 报主控，禁自行改。
        _type_prior = _TYPE_PRIOR.get(_ktype, 1.0)
        if _type_prior != 1.0:
            final = min(1.0, max(0.0, final * _type_prior))
        row["rank"] = final
        row["vec_score"] = round(vec_s, 4)
        row["fts_score"] = round(fts_s, 4)
        row["final_score"] = round(final, 4)
        if vec_s > 0 and fts_s > 0:
            row["source"] = "vec+fts"
        elif vec_s > 0:
            row["source"] = "vec"
        else:
            row["source"] = "fts"
        # snippet: 取content中匹配查询词前后各60字符（task 253 follow-up: 问题3）
        row["snippet"] = _make_snippet(row.get("content", ""), query)
        # explain: 检索解释性元数据（task 253 P2: 四小弟审计问题2）
        row["explain"] = {
            "vec_score": round(vec_s, 4),
            "fts_score": round(fts_s, 4),
            "final_score": round(final, 4),
            "vec_weight": effective_vec_weight,
            "fts_weight": effective_fts_weight,
            "source": row["source"],
            "shadow_layer_boost": round(_shadow_layer_boost, 4),
            "quality_boost": round(_quality_boost.get(_ktype, 0.0), 4),
            "type_prior": round(_type_prior, 4),      # 1401-d5a：独立乘法先验（与 additive 的 quality_boost 分开显示）
            "outcome_boost": round(_outcome_boost, 4),
            "ref_boost": round(_ref_boost, 4),        # Task616 维度
            "decay_mult": round(_decay_mult, 4),      # Task616 维度
            "rank_method": "weighted_fusion_v3",
        }
        results.append(row)

    # 校准平移放在这里：融合分已算出，任何截断（连重排候选池的裁切也算）都还没发生
    for row in results:
        apply_calibration(row)
    results.sort(key=lambda x: x["final_score"], reverse=True)

    # ---- Task 458: Reranker 精排（cross-encoder）----
    # 在 fusion sort 后、父文档去重前对 top-pool 精排。
    # 失败降级（_rerank_via_worker 返 None，跳过用原融合分）。
    _rr_meta = {"applied": False, "reason": "skipped", "ms": 0.0, "pool": 0, "doc_chars": 0,
               "missing_from_rerank": 0}
    if RERANK_ENABLED and len(results) > top_k:
        _pool_cap = _rerank_pool_size(top_k)          # 2611269949：缺省恒 16；按需要取要显式开环境变量
        pool = results[:_pool_cap]
        reranked = _rerank_via_worker(query, pool, _rr_meta)
        if reranked:
            # 1401-d5a 契约修正（二轮）：rerank 回写归一化相关性分后【再乘
            # type_prior 并重排】——第一版「精排让位相关性」实测证伪：reranker
            # 按词面语义把检索统计报告切片（#72209）排进 MuMu/superseded 查询
            # top1，经验内核优先目标落空。先验必须贯穿全链（召回融合+精排），
            # 乘后重排保「顺序=score 降序」契约。explain 双记录：rerank_score
            # （纯相关性）+ type_prior（最终生效先验）可分追溯。
            for _row in reranked:
                _rrs = _row.pop("_rerank_score", None)
                if _rrs is None:
                    continue
                _prior = _TYPE_PRIOR.get(_row.get("knowledge_type", "document"), 1.0)
                _fs = min(1.0, max(0.0, _rrs * _prior))
                _row["rank"] = _fs
                _row["final_score"] = round(_fs, 4)
                # 重排分数整条替换了融合分，所以在它之上重新平移，权重仍然只用一次
                apply_calibration(_row)
                _exp = _row.get("explain") or {}
                _exp["rerank_score"] = round(_rrs, 4)
                _exp["type_prior"] = round(_prior, 4)
                _exp["rank_method"] = "weighted_fusion_v3+rerank×prior"
                _row["explain"] = _exp
            results = _merge_reranked(reranked, pool, results, _pool_cap, _rr_meta)

    # ---- 2611269944：可见性——这次有没有重排、花了多久、为什么没重排 ----
    # 挂在每行的 explain 里（explain 已是既有字段，加子键是增量改动）；API 调用方原样透传。
    for _row in results:
        _exp = _row.get("explain")
        if not isinstance(_exp, dict):
            _exp = {}
        _exp["rerank"] = dict(_rr_meta)
        _row["explain"] = _exp

    # ---- 父文档去重：同一文档的多个 chunk 只保留最高分 ----
    seen_parents = set()
    deduped = []
    for row in results:
        pkey = parent_path(row.get("path"), row.get("id"))
        if pkey in seen_parents:
            continue
        seen_parents.add(pkey)
        deduped.append(row)
        if len(deduped) >= top_k + offset:
            break

    # 应用offset偏移（task 253 P2: 分页检索 — 去重后截断，非SQL层）
    deduped = deduped[offset:offset + top_k]

    # 统一返回字段（task 253 follow-up: 三小弟审计问题2 — 字段不一致）
    for row in deduped:
        row.setdefault("final_score", round(row.get("rank", 0.0), 4))
        row.setdefault("vec_score", 0.0)
        row.setdefault("fts_score", 0.0)
        row.setdefault("source", "unknown")
        row.setdefault("snippet", "")
        row.setdefault("explain", {})

    # ---- task 1455: 关系边表一跳扩展（graph_expand=True 才走）----
    # 命中旧经验（存在 supersedes 入边=已被新版取代）→ 附新版指引。
    # annotate 模式只标注不动序列；promote 模式把新版上浮进结果：分数取旧条的校准前分数、
    # 权重取新版自己的，平移一次后按分数插到它该在的位置，explain 里标清楚分数与权重各从哪来。
    if graph_expand and deduped:
        from nexusos_mem import relation as _relation
        # 任务 2612121932：指引以旧条目现在「被谁取代」的一栏为准——没有边的、边已过时的（旧条目被恢复
        # 或改指别的新版）都给现在的那一个，指向自己的不标；仍然是一次批量查询（从前只认边表里的入边）
        _edges = _relation.superseded_guidance_in_batch(
            conn, [r["id"] for r in deduped])
        if _edges:
            for row in deduped:
                _e = _edges.get(row["id"])
                if _e:
                    row["superseded_by_new"] = _e
                    _exp = row.get("explain") or {}
                    _exp["graph_edge"] = "supersedes_in"
                    row["explain"] = _exp
            if graph_mode == "promote":
                # 新版完整行批量取（字段对齐上面向量路 SELECT，够展示用）
                _new_ids = [e["id"] for e in _edges.values()]
                _cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
                _cur.execute(
                    """
                    SELECT id, title, content, source_agent, tags, project,
                           task_id, knowledge_type, shadow_code, confidence,
                           created, path, context_coord, outcome, ref_count,
                           updated, COALESCE(calibration_weight, 1.0) AS calibration_weight
                    FROM knowledge WHERE id = ANY(%s)
                    """,
                    (_new_ids,),
                )
                _new_rows = {r["id"]: dict(r) for r in _cur.fetchall()}
                _cur.close()
                _existing = {r["id"] for r in deduped}
                _promoted = []
                _out = []
                for row in deduped:
                    _e = row.get("superseded_by_new")
                    if (_e and _e["id"] in _new_rows
                            and _e["id"] not in _existing):
                        _promoted.append(_promoted_row(row, _new_rows[_e["id"]], query))
                        _existing.add(_e["id"])
                    _out.append(row)
                for _nr in _promoted:
                    _insert_by_final_score(_out, _nr)
                deduped = _out
        # ---- 1522 C 项: relates 边 riding（citation 关联条目批量一跳）----
        # 只标注不动序列（annotate 语义，无 promote 变体——relates 无主次
        # 方向，上浮没有依据）。防爆: 每命中条目上限 RELATED_CAP 条。
        # Task1533: provenance（血缘）边同池参与一跳扩关联——血缘邻居
        # （同任务产物/同分片）与 citation 邻居对检索者同为高价值上下文。
        # Task1537: semantic（语义）边 opt-in——默认不进扩联池（增值层先试点，
        # 验证数据回流跑稳后再议默认行为），include_semantic=True 才加入；
        # related 条目统一带 rel_type 标记供消费端区分邻居性质。
        _RELATED_CAP = 5
        _hit_ids = [r["id"] for r in deduped]
        _riding_types = ("relates", "provenance", "semantic") if include_semantic \
            else ("relates", "provenance")
        _related_map = {}
        with conn.cursor() as _rc:
            if readmodel:
                # Task1538 M3: 读模型视角（opt-in）——related 换 readmodel_edge 源。
                # 端点统一 identity 空间：命中行经其 mem 身份行找邻居，对端是
                # mem 的折叠回知识条目展示（vault_doc 等非 mem 邻居不进 related
                # ——本接口契约只回知识条目，文件邻居由 knowledge-dig 消费）。
                _rc.execute(
                    """
                    SELECT hi.mem_id AS anchor, k.id, k.title
                    FROM readmodel_edge e
                    JOIN knowledge_identity hi
                      ON hi.identity_kind='mem' AND hi.mem_id = ANY(%s)
                     AND (hi.id = e.src_identity OR hi.id = e.dst_identity)
                    JOIN readmodel_node other
                      ON other.identity_id = CASE WHEN hi.id = e.src_identity
                                                  THEN e.dst_identity ELSE e.src_identity END
                    JOIN knowledge k ON k.id = other.mem_id
                    WHERE e.src_identity <> e.dst_identity
                      AND k.deprecated = FALSE
                    ORDER BY k.id
                    """,
                    (_hit_ids,),
                )
                for _anchor, _oid, _otitle in _rc.fetchall():
                    _lst = _related_map.setdefault(_anchor, [])
                    if len(_lst) < _RELATED_CAP and _oid not in _hit_ids:
                        _lst.append({"id": _oid, "title": _otitle})
            else:
                _rc.execute(
                    """
                    SELECT kr.src_id, kr.dst_id, kr.rel_type, k.id, k.title, k.deprecated
                    FROM knowledge_relation kr
                    JOIN knowledge k
                      ON k.id = CASE WHEN kr.src_id = ANY(%s) THEN kr.dst_id ELSE kr.src_id END
                    WHERE (kr.src_id = ANY(%s) OR kr.dst_id = ANY(%s))
                      AND kr.rel_type = ANY(%s)
                      AND k.deprecated = FALSE
                    ORDER BY kr.id
                    """,
                    (_hit_ids, _hit_ids, _hit_ids, list(_riding_types)),
                )
                for _sid, _did, _rtype, _oid, _otitle, _ in _rc.fetchall():
                    _anchor = _sid if _sid in set(_hit_ids) else _did
                    _lst = _related_map.setdefault(_anchor, [])
                    # 邻居已在结果集里则不重复列（riding 是"结果之外的扩展"语义）
                    if len(_lst) < _RELATED_CAP and _oid not in _hit_ids:
                        _lst.append({"id": _oid, "title": _otitle, "rel_type": _rtype})
        if _related_map:
            for row in deduped:
                _rel = _related_map.get(row["id"])
                if _rel:
                    row["related"] = _rel
                    _exp = row.get("explain") or {}
                    _exp["graph_edge"] = (_exp.get("graph_edge", "")
                                          + "+relates_riding").lstrip("+")
                    if any(_r.get("rel_type") == "semantic" for _r in _rel):
                        _exp["graph_edge"] += "+semantic_riding"
                    row["explain"] = _exp
    if _379_restore:  # Task 379: 恢复传入 conn 的原 autocommit 状态
        try:
            conn.autocommit = _379_ac
        except Exception:
            pass
    return deduped


# ---------------------------------------------------------------------------
# PostgreSQL FTS + ILIKE 搜索（task 245 后为降级路径，保留）
# ---------------------------------------------------------------------------

# 2611111772 F2：词元 OR tsquery 构造——白名单消毒 + 去重保序 + 上限截断。
# 白名单含 CJK 基本/扩展A + 假名 + 字母数字-_；' 引号形态由拼接侧控制，
# 正则已排除 ' 与全部 tsquery 操作符字符，无注入面。
_TSQ_TOKEN_RE = re.compile(r"[0-9A-Za-z_\u3400-\u4DBF\u4E00-\u9FFF\u3040-\u30FF-]+")
_TSQ_MAX_TOKENS = 8  # 1755 实测查询词元 2-7 为主；截断防超长查询拖慢 FTS


def _or_tsquery_parts(tokenized: str) -> List[str]:
    """消毒后的去重词元列表（小写保序，截断 _TSQ_MAX_TOKENS）。"""
    seen = set()
    uniq = []
    for t in _TSQ_TOKEN_RE.findall(tokenized or ""):
        low = t.lower()
        if low not in seen:
            seen.add(low)
            uniq.append(low)
    return uniq[:_TSQ_MAX_TOKENS]


def _or_tsquery(tokenized: str) -> str:
    """词元 OR 拼接的 to_tsquery 字面量；无合法词元返回 ''（调用侧退回 AND）。"""
    return " | ".join(f"'{t}'" for t in _or_tsquery_parts(tokenized))

WINDOW_BOUND_SENTINEL = "__NEXUS_WINDOW_BOUND__"


def fts_split_enabled() -> bool:
    """2611269916：全文检索候选集拆分开关（**缺省开**）。

    False → 旧语句（逐字节不变），回滚 = `NEXUS_FTS_SPLIT=0` + 重启服务。
    env 现读现判（与 `tokenize_zh.jieba_enabled` 同口径，切开关不用改代码）。
    """
    return os.environ.get("NEXUS_FTS_SPLIT", "1").strip().lower() not in ("0", "false", "off", "no")


def _substr_chars(query: str) -> int:
    """可用字符数（去空白）。短查询 = 少于 3 个字符：三元组切不出内部三元组，索引帮不上忙。"""
    return len(re.sub(r"\s+", "", query or ""))


def build_fts_sql(
    query: str,
    include_failed: bool = False,
    top_k: int = 5,
    knowledge_type: Optional[str] = None,
    project: Optional[str] = None,
    tag: Optional[str] = None,
    offset: int = 0,
    core_only: bool = False,
    pool: str = "all",
    graph_expand: bool = False,
) -> dict:
    """拼出全文检索的语句与参数（**单一真源**：pg_fts_search 与基准/对比脚本共用）。

    2611269916 三态（`mode` 字段）：
      old          旧语句，**逐字节不变**——开关关 / 分词关 / 退化查询（无合法词元）时
      old-short    旧语句——**短查询（可用字符 < 3）刻意不走近道**：三元组索引对 2 字以内的模式
                   切不出内部三元组，而词元前缀匹配对 ILIKE 的覆盖率实测只有 ~10%（前 100 条），
                   逐字前缀候选也只有 89.1% 中位数（<95% 的验收线）。降标准不如不改，留给主控裁定
                   （见 output/files/parity-report.md §短查询）
      split-long   四个条件各一支（两个 GIN 全文索引 + title/content 三元组索引），UNION 去重后
                   回表算 rank/tok_hits —— 候选集合与旧语句的 OR 完全相同

    新形态与旧语句的候选集合相同（词元 OR 子串，UNION 去重），排序/分页/过滤/rank/tok_hits 算法不变。
    返回 {"sql","params","mode","fallback_sql","fallback_params"}。
    """
    ilike_condition = "(title ILIKE %s OR content ILIKE %s)"
    # task/1452: 中文 FTS jieba 双轨——查询侧与写入侧共用 tokenize_zh 同源分词
    # （两侧词表不一致=词级匹配失效，1449 草稿 §2.3 命门）。flag on：query 分词后
    # 双列 OR（search_vector_zh 词级命中优先，search_vector 保底未回填行+英文），
    # rank 同步双列 GREATEST；flag off：原串+单列条件，SQL 与改造前逐字节一致
    # （双轨灰度回滚生命线）。ILIKE 恒用原始 query——分词插空格破坏连续子串语义。
    from nexusos_mem.tokenize_zh import jieba_enabled as _fts_jieba_on, tokenize_for_query as _tok_query
    _jieba_on = _fts_jieba_on()
    _tsq = ""
    if _jieba_on:
        fts_query = _tok_query(query)
        # 2611111772 F2（1755 诊断 ★★★）：plainto_tsquery 是 AND 语义——
        # 2-7 词元须同行全中，中文实测 0-1 行候选=零召回主因。改词元 OR
        # 拼接（to_tsquery 引号形态）：任一词元命中即入候选，多词元命中自然
        # 拿更高 ts_rank；噪声由 ORDER BY rank + rerank 吸收（量化见基准
        # 2611111772 report）。消毒=白名单剥离 tsquery 语法字符（防查询文本
        # 注入 &|!():' 操作符）；无合法词元退回旧 AND 形态（退化查询兜底）。
        # flag off 路径不动——双轨回滚生命线保持逐字节旧 SQL。
        _tsq = _or_tsquery(fts_query)
        if _tsq:
            fts_condition = ("(search_vector_zh @@ to_tsquery('simple', %s)"
                             " OR search_vector @@ to_tsquery('simple', %s))")
            rank_fts = ("ts_rank(search_vector_zh, to_tsquery('simple', %s)),"
                        " ts_rank(search_vector, to_tsquery('simple', %s))")
            fts_params = [_tsq, _tsq]
        else:
            fts_condition = ("(search_vector_zh @@ plainto_tsquery('simple', %s)"
                             " OR search_vector @@ plainto_tsquery('simple', %s))")
            rank_fts = ("ts_rank(search_vector_zh, plainto_tsquery('simple', %s)),"
                        " ts_rank(search_vector, plainto_tsquery('simple', %s))")
            fts_params = [fts_query, fts_query]
    else:
        fts_query = query
        fts_condition = "search_vector @@ plainto_tsquery('simple', %s)"
        rank_fts = "ts_rank(search_vector, plainto_tsquery('simple', %s))"
        fts_params = [fts_query]

    where_extra = ""
    params_extra = []
    if knowledge_type:
        where_extra += " AND knowledge_type = %s"
        params_extra.append(knowledge_type)
    if project:
        where_extra += " AND project = %s"
        params_extra.append(project)
    if tag:
        where_extra += " AND %s = ANY(tags)"
        params_extra.append(tag)
    if core_only:
        where_extra += " AND knowledge_type IN ('experience','finding','decision','pitfall')"
    # 1401-d5a T2：pool 分池（与 pgvector_search 同口径，降级链行为一致）
    if pool == "experience":
        where_extra += (" AND knowledge_type IN ('experience','pitfall',"
                        "'counterexample','finding','decision')")
    elif pool == "document":
        where_extra += " AND knowledge_type = 'document'"
    _where_failed = exclude_failed_condition(include_failed)
    where_extra += _where_failed

    # task 1455: graph_expand 同口径放宽（与向量路一致，见 pgvector_search）
    _sup_filter = "" if graph_expand else " AND superseded_by IS NULL"

    # task 253 修复: 旧版 DISTINCT ON (id)+ORDER BY id 让 LIMIT 取的是"id 最小"
    # 而非"rank 最高"的行（id 本身是主键，DISTINCT ON 纯属多余）。
    #
    # 2611111772 F2 阶梯（首轮基准实证后加）：纯 OR 候选洪泛——单 token 命中行
    # 与多 token 命中行在 rank 上不可分（ts_rank 0.03-0.1 全被 core 0.15 垫平），
    # `id DESC` 平局裁决让最新行灌满 top5（首轮 AFTER 实测 hit 0.280→0.040）。
    # 软阈值=词元命中数 ladder：tok_hits 高者先排（多 token 命中=更强相关信号），
    # 不做硬过滤（保 OR 召回——online 臂 recall +0.058 的收益来源）；单 token
    # 查询 ladder 退化恒 0/1，等价旧排序。词元内联字面量（白名单已消毒无引号）。
    _tok_ladder = ""
    _order_head = "rank DESC"
    if _jieba_on and _tsq:
        _parts = _or_tsquery_parts(fts_query)
        if len(_parts) >= 2:
            _hits = [f"(CASE WHEN search_vector_zh @@ to_tsquery('simple', '{t}')"
                     f" OR search_vector @@ to_tsquery('simple', '{t}') THEN 1 ELSE 0 END)"
                     for t in _parts]
            _tok_ladder = ",\n               (" + " + ".join(_hits) + ") AS tok_hits"
            _order_head = "tok_hits DESC, rank DESC"

    _cols = ("id, title, content, source_agent, tags, project, task_id,\n"
             "               knowledge_type, shadow_code, confidence, created, path,\n"
             "               context_coord, outcome, ref_count, updated,\n"
             "               COALESCE(calibration_weight, 1.0) AS calibration_weight,")
    _rank_block = ("GREATEST(\n"
                   f"                    {rank_fts},\n"
                   "                    CASE WHEN title ILIKE %s OR content ILIKE %s THEN 0.5 ELSE 0 END,\n"
                   "                    CASE WHEN knowledge_type IN ('experience','finding','decision','pitfall')\n"
                   "                         THEN 0.15 ELSE 0 END\n"
                   f"                ) AS rank{_tok_ladder}")

    # ── 旧语句：逐字节保留（开关关 / 分词关 / 退化查询都走这里）──────────────
    sql_old = (f"\n        SELECT {_cols}\n"
               f"               {_rank_block}\n"
               f"        FROM knowledge\n"
               f"        WHERE ({fts_condition} OR {ilike_condition})\n"
               f"          {_sup_filter} AND COALESCE(deprecated, FALSE) = FALSE{where_extra}\n"
               f"        ORDER BY {_order_head}, id DESC\n"
               f"        LIMIT %s OFFSET %s\n"
               f"    ")
    # 参数序：GREATEST（rank_fts 1-2 个 + ILIKE 2 个）→ WHERE（fts_condition 1-2 个 + ILIKE 2 个）
    params_old = [*fts_params, f"%{query}%", f"%{query}%",  # GREATEST
                  *fts_params,  # FTS（WHERE）
                  f"%{query}%", f"%{query}%",  # ILIKE（WHERE）
                  ] + params_extra + [top_k, offset]

    # 2611269917：给「窗口近路」与「rank>0.5 例外守卫」备好语句（同一处拼，避免三份口径）
    # 窗口语句 = 旧语句 + `AND id > %s`（只扫最新的一段）；占位值先放 BOUND 哨兵，
    # 由调用方按窗口宽度替换（哨兵是字符串，真漏替换也只会让 SQL 报错，不会静默算错）。
    _win_where = f"  {_sup_filter} AND COALESCE(deprecated, FALSE) = FALSE{where_extra} AND id > %s"
    window_sql = (f"\n        SELECT {_cols}\n"
                  f"               {_rank_block}\n"
                  f"        FROM knowledge\n"
                  f"        WHERE ({fts_condition} OR {ilike_condition})\n"
                  f"{_win_where}\n"
                  f"        ORDER BY {_order_head}, id DESC\n"
                  f"        LIMIT %s OFFSET %s\n"
                  f"    ")
    window_params = ([*fts_params, f"%{query}%", f"%{query}%",
                      *fts_params, f"%{query}%", f"%{query}%"]
                     + params_extra + [WINDOW_BOUND_SENTINEL, None, None])
    if len(fts_params) < 2:      # 分词关：没有词元轨，窗口近路无从判据 → 不给窗口语句
        window_sql, window_params = None, None
    # rank>0.5 例外守卫：只有词元支能超过 0.5（子串支的 0.5 是 CASE 常量），所以只查两个词元列，
    # 各自单独一支（单列 → GIN 索引可用），只数「窗口之外」的行。
    guard_sql = (f"\n        SELECT count(*) FROM (\n"
                 f"            SELECT id FROM knowledge\n"
                 f"            WHERE search_vector_zh @@ to_tsquery('simple', %s)\n"
                 f"              AND ts_rank(search_vector_zh, to_tsquery('simple', %s)) > 0.5\n"
                 f"              AND id <= %s {_sup_filter} AND COALESCE(deprecated, FALSE) = FALSE{where_extra}\n"
                 f"            UNION\n"
                 f"            SELECT id FROM knowledge\n"
                 f"            WHERE search_vector @@ to_tsquery('simple', %s)\n"
                 f"              AND ts_rank(search_vector, to_tsquery('simple', %s)) > 0.5\n"
                 f"              AND id <= %s {_sup_filter} AND COALESCE(deprecated, FALSE) = FALSE{where_extra}\n"
                 f"        ) _g\n    ")
    # 守卫语句要两个词元列各一个 tsquery 参数 —— 分词关（fts_params 只有一个值）时没有这个词元支，
    # 也不会有窗口近路，直接把守卫置空（调用方 _window_shortcut 会因 window_sql 为 None 直接放弃）。
    if len(fts_params) >= 2:
        guard_sql, guard_params = guard_sql, [fts_params[0], fts_params[0], WINDOW_BOUND_SENTINEL] \
            + params_extra + [fts_params[1], fts_params[1], WINDOW_BOUND_SENTINEL] + params_extra
    else:
        guard_sql, guard_params = None, None

    if not (_jieba_on and _tsq and fts_split_enabled()):
        return {"sql": sql_old, "params": params_old, "mode": "old",
                "fallback_sql": sql_old, "fallback_params": params_old,
                "tokens_n": len(_or_tsquery_parts(fts_query)) if (_jieba_on and _tsq) else 0,
                "has_tok_hits": False, "window_sql": None, "window_params": None,
                "guard_sql": None, "guard_params": None}
    if _substr_chars(query) < 3:
        # 短查询：三元组索引用不上，词元前缀的召回覆盖率实测 < 验收线（见 docstring / parity-report）。
        # 宁可这一条继续慢，也不把该召回的漏掉；要不要给大对象建二元组索引由主控裁定。
        logger.debug("[2611269916] 短查询走旧语句（%r，可用字符 <3）", query)
        return {"sql": sql_old, "params": params_old, "mode": "old-short",
                "fallback_sql": sql_old, "fallback_params": params_old,
                "tokens_n": len(_or_tsquery_parts(fts_query)) if (_jieba_on and _tsq) else 0,
                "has_tok_hits": bool(_tok_ladder),
                "window_sql": window_sql, "window_params": window_params,
                "guard_sql": guard_sql, "guard_params": guard_params}

    # ── 新形态：每个条件单独一支，各走自己的索引 ────────────────────────────
    # 为什么不是「词元一支 + 子串一支」两支：词元支里的 `zh @@ q OR vec @@ q` 两列 OR，
    # 优化器估出 7% 选择率 → 选 Seq Scan（实测 766ms/766k 缓冲页）。拆成单列单支后
    # 每支都是 Bitmap Index Scan（zh 24.6ms / vec 5.3ms），UNION 去重后候选集合与旧
    # 语句的 OR 完全相同（这是等价变换，不是放宽/收紧）。
    _filt = f" {_sup_filter} AND COALESCE(deprecated, FALSE) = FALSE{where_extra}"
    sql_new = (f"\n        WITH cand AS MATERIALIZED (\n"
               f"            SELECT id FROM knowledge\n"
               f"            WHERE search_vector_zh @@ to_tsquery('simple', %s){_filt}\n"
               f"            UNION\n"
               f"            SELECT id FROM knowledge\n"
               f"            WHERE search_vector @@ to_tsquery('simple', %s){_filt}\n"
               f"            UNION\n"
               f"            SELECT id FROM knowledge\n"
               f"            WHERE title ILIKE %s{_filt}\n"
               f"            UNION\n"
               f"            SELECT id FROM knowledge\n"
               f"            WHERE content ILIKE %s{_filt}\n"
               f"        )\n"
               f"        SELECT {_cols}\n"
               f"               {_rank_block}\n"
               f"        FROM knowledge\n"
               f"        WHERE id IN (SELECT id FROM cand)\n"
               f"        ORDER BY {_order_head}, id DESC\n"
               f"        LIMIT %s OFFSET %s\n"
               f"    ")
    # 2611269917：参数顺序严格按**语句文本里 %s 出现的先后**排（CTE 四支在前、主查询的 rank 在后）。
    # 上一单按「先主查询后四支」排，只因同一占位符的值恰好相同才对得上——这一单改成文本序，
    # 并由 test_fts_cut2.py 的「把参数按序填回文本」测试锁住。
    params_new = ([fts_params[0]] + params_extra                      # 支1：zh + 该支过滤
                  + [fts_params[1]] + params_extra                    # 支2：vec
                  + [f"%{query}%"] + params_extra                     # 支3：title ILIKE
                  + [f"%{query}%"] + params_extra                     # 支4：content ILIKE
                  + [*fts_params, f"%{query}%", f"%{query}%"]         # 主查询 rank（ts_rank×2 + ILIKE×2）
                  + [top_k, offset])
    mode = "split-long"
    return {"sql": sql_new, "params": params_new, "mode": mode,
            "fallback_sql": sql_old, "fallback_params": params_old,
            "tokens_n": len(_or_tsquery_parts(fts_query)) if (_jieba_on and _tsq) else 0,
            "has_tok_hits": bool(_tok_ladder),
            "window_sql": window_sql, "window_params": window_params,
            "guard_sql": guard_sql, "guard_params": guard_params}


WINDOW_SIZES = (2000, 8000, 32000)   # 2611269917：窗口近路的窗口宽度（依次放大，放到全表之前就放弃）
_PLAN_CACHE_MAX = 256                # 「走哪条路」的缓存上限（查询原文+过滤 -> 计划里有没有顺序扫）
_PLAN_ROUTE_CACHE: dict = {}


def fts_shortcut_enabled() -> bool:
    """2611269917：窗口近路 + 计划守卫的总开关（**缺省开**）。

    关掉 = 回到 2611269916 的行为（长查询四支、短查询旧语句），用于对照与回滚。
    env 现读现判（与 jieba/split 两个开关同口径）。
    """
    return os.environ.get("NEXUS_FTS_SHORTCUT", "1").strip().lower() not in ("0", "false", "off", "no")


def _restore_statement_timeout(conn, timeout_ms=None):
    """2611269944：回滚之后把语句超时重新设上。

    为什么需要：回滚会撤掉本事务里先前 `SET statement_timeout` 的效果（主控实测：设 1234 → 出错回滚 → SHOW 是 0），
    退回旧语句的那一路于是失去预算保护——正是「检索挂死」要防的东西。超时值可注入，缺省与检索预算一致。
    重设失败只记日志（不能让检索崩），但必须留下痕迹——不许静默。
    """
    ms = _SEARCH_PG_TIMEOUT_MS if timeout_ms is None else int(timeout_ms)
    try:
        _c = conn.cursor()
        try:
            _c.execute("SET statement_timeout = %s", (ms,))
        finally:
            _c.close()
        return ms
    except Exception as _e_restore:  # noqa: BLE001 — 重设失败不抛，但要留日志
        logger.warning("[2611269944] 退路重设语句超时失败（预算 %sms 未生效）: %s: %s",
                       ms, type(_e_restore).__name__, str(_e_restore).splitlines()[0][:120])
        return None


def _bound_params(params, bound, limit=None, offset=None):
    """把窗口语句里的 BOUND 哨兵换成真实 id 边界（给了 limit 就顺带换末尾的 LIMIT/OFFSET）。

    参数按语句文本里的出现顺序排（2611269917 的纪律），这里只做「同位替换」，不重排。
    """
    out = [bound if p == WINDOW_BOUND_SENTINEL else p for p in params]
    if limit is not None:
        out[-2], out[-1] = limit, offset
    return out


def _first_value(row):
    """RealDictCursor / 普通游标两种返回形状都取出第一个值。"""
    if isinstance(row, dict):
        return next(iter(row.values()))
    return row[0]


def _plan_probe(cur, sql, params):
    """EXPLAIN (FORMAT JSON) → (knowledge 上有没有顺序扫, 顶层 Total Cost)。

    只看计划、不执行（EXPLAIN 不带 ANALYZE）；解析失败按「有顺序扫、代价无穷」处理，
    让调用方退到旧语句（默认值落在不冒险的一侧）。
    """
    cur.execute("EXPLAIN (FORMAT JSON) " + sql, params)
    plan = _first_value(cur.fetchone())
    if isinstance(plan, str):
        plan = json.loads(plan)
    if isinstance(plan, list):
        plan = plan[0]
    total = float(plan.get("Total Cost") or 0.0) if isinstance(plan, dict) else 0.0
    node = plan.get("Plan") if isinstance(plan, dict) else None

    def walk(n):
        if not isinstance(n, dict):
            return False
        if (str(n.get("Node Type", "")) == "Seq Scan"
                and str(n.get("Relation Name", "")) == "knowledge"):
            return True
        return any(walk(child) for child in (n.get("Plans") or []))

    return walk(node), total


def _plan_has_seq_scan_knowledge(cur, sql, params) -> bool:
    """只问「有没有顺序扫」（给测试与外部调用留的薄封装）。"""
    return _plan_probe(cur, sql, params)[0]


def _window_shortcut(cur, built, top_k, offset, route_sink=None):
    """近路一：并列最新 → 只扫最新的一段。判据成立返回行（可直接用），不成立返回 None。

    判据（任务书 references §3，成立才允许直接返回；不成立就是「不确定」，必须放大窗口或放弃）：
      ① 窗口里取到至少 R = offset + top_k 行；
      ② 窗口内第 R 行的 rank == 0.5；
      ③ 多词元查询里该行 tok_hits == n（tok_hits 不可能超过 n；单词元查询这一条恒真）；
      ④ 窗口**之外**没有 rank > 0.5 的行（守卫语句按词元列单列各一支，走 GIN 索引数）。
    为什么够：窗口外的行 id 更小，并列时一定排在窗口内行之后；要挤到第 R 行之前，
    它的 (tok_hits, rank) 必须更大 —— tok_hits ≤ n 被 ③ 封住，唯一出口是 rank > 0.5，由 ④ 兜住。
    """
    if not built.get("window_sql") or int(built.get("tokens_n") or 0) <= 0:
        return None
    cur.execute("SELECT max(id) FROM knowledge")
    max_id = int(_first_value(cur.fetchone()) or 0)
    if not max_id:
        return None
    r_need = int(offset) + int(top_k)
    n_tok = int(built["tokens_n"])
    for width in WINDOW_SIZES:
        bound = max_id - width
        cur.execute(built["window_sql"], _bound_params(built["window_params"], bound, r_need, 0))
        rows = [dict(r) for r in cur.fetchall()]
        if len(rows) < r_need:
            logger.debug("[2611269917] 近路一 W=%s 只有 %s 行（需要 %s），放大窗口", width, len(rows), r_need)
            continue
        last = rows[r_need - 1]
        if abs(float(last.get("rank") or 0.0) - 0.5) > 1e-9:
            # 不是「并列最新」（按档位排），近路一不适用 —— 交给近路二
            return None
        if built.get("has_tok_hits") and int(last.get("tok_hits") or 0) != n_tok:
            return None
        cur.execute(built["guard_sql"], _bound_params(built["guard_params"], bound))
        n_over = int(_first_value(cur.fetchone()) or 0)
        if n_over:
            # 窗口外还有 rank>0.5 的行 —— 判据不成立，不将就，交给近路二（任务书 §8 点名）
            logger.info("[2611269917] 近路一 W=%s 放弃：窗口外有 %s 行 rank>0.5", width, n_over)
            return None
        if route_sink is not None:
            route_sink["route"] = f"window-{width}"
        return rows[int(offset):int(offset) + int(top_k)]
    return None


def pg_fts_search(
    conn,
    query: str,
    include_failed: bool = False,
    top_k: int = 5,
    knowledge_type: Optional[str] = None,
    project: Optional[str] = None,
    tag: Optional[str] = None,
    offset: int = 0,
    core_only: bool = False,
    pool: str = "all",
    graph_expand: bool = False,
    route_sink: Optional[dict] = None,
) -> List[dict]:
    """PostgreSQL 全文搜索（FTS）+ ILIKE 子串匹配（中文补充）。

    2611269916 把「四条件同层 OR」拆成四支各走索引；2611269917 再加两道近路 + 修退路：
      近路一（窗口）：排序是 `tok_hits DESC, rank DESC, id DESC`，模糊匹配命中的行并列 0.5、
                      并列按 id 倒序 —— 对「并列最新」的查询只扫最新的一段（判据见 _window_shortcut）。
      近路二（计划）：先 EXPLAIN，四支语句只要在 knowledge 上出现顺序扫，就直接跑旧语句（不再变慢）。
      退路：新语句**形状**出错时先回滚事务再执行旧语句（psycopg2 一条语句出错后事务即中止，
            不回滚后续语句全被拒）；超时/连接类异常照旧往上抛，不吞。

    Args:
        conn: psycopg2 连接
        query: 搜索文本
        knowledge_type/project/tag: 可选过滤条件
        route_sink: 可选，传入一个 dict 收集本次实际走的路（`route_sink["route"]`，给基准/召回脚本用）

    Returns:
        [{"id", "title", ..., "rank", "source"="pg_fts"}, ...]
    """
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    built = build_fts_sql(
        query, include_failed=include_failed, top_k=top_k,
        knowledge_type=knowledge_type, project=project, tag=tag, offset=offset,
        core_only=core_only, pool=pool, graph_expand=graph_expand,
    )
    route = built["mode"]
    results = None

    # ── 路由（2611269917）──────────────────────────────────────────────────
    # 短查询（old-short）：窗口近路是它唯一的快速路径，先试；判据不成立就照旧走旧语句。
    # 长查询（split-long）：先花约 1ms 看计划 —— 计划干净就直接用四支（不试窗口，省掉窗口扫描的额外开销）；
    #   计划要吃顺序扫才试窗口近路，仍不成立就退回旧语句。两个等价语句都可用时按计划代价挑更便宜的，
    #   这样「比修复前慢」的空间被压到计划估算误差以内。
    _sink = route_sink if route_sink is not None else {}
    if fts_shortcut_enabled() and built["mode"] == "old-short":
        results = _window_shortcut(cur, built, top_k, offset, _sink)
        if results is not None:
            route = _sink.get("route", "window")

    if results is None:
        sql_run, params_run = built["sql"], built["params"]
        if fts_shortcut_enabled() and built["mode"] == "split-long":
            _ck = (query, include_failed, top_k, knowledge_type, project, tag, offset,
                   core_only, pool, graph_expand)
            _cached = _PLAN_ROUTE_CACHE.get(_ck)
            if _cached is None:
                try:
                    # 判据（2611269917 的「永不变慢」口径）：**旧语句自己不吃顺序扫就一律用旧语句**
                    # —— 那是修复前的形态，等于把「不比修复前慢」变成结构保证，而不是估算赌博。
                    # 旧语句要吃顺序扫（修复前就是慢的那一类）才考虑换：先窗口近路，再四支。
                    _seq_old, _cost_old = _plan_probe(cur, built["fallback_sql"], built["fallback_params"])
                    if not _seq_old:
                        _cached = "old-fast"      # 旧语句走索引 → 保持修复前形态（不冒估算误差的险）
                    else:
                        _seq_new, _cost_new = _plan_probe(cur, built["sql"], built["params"])
                        _cached = "old" if _seq_new else "split"
                except Exception as _e_plan:  # noqa: BLE001 — 看计划失败不能影响检索
                    # 2611269944：EXPLAIN 在服务端出错会让事务中止（psycopg2 的「事务已中止」是 InternalError），
                    # 所以这里必须先回滚、并**直接改用旧语句**——新语句的形状已经证明有问题，不必再去执行它。
                    logger.warning("[2611269944] EXPLAIN 失败（回滚后直接用旧语句）: %s: %s",
                                   type(_e_plan).__name__, str(_e_plan).splitlines()[0][:120])
                    _rolled = False
                    try:
                        conn.rollback()
                        _rolled = True
                    except Exception as _e_rb:  # noqa: BLE001
                        logger.warning("[2611269944] 看计划失败后回滚也失败: %s", type(_e_rb).__name__)
                    _restore_statement_timeout(conn)
                    _cached = "plan-error-old" if _rolled else "old"
                if len(_PLAN_ROUTE_CACHE) >= _PLAN_CACHE_MAX:
                    _PLAN_ROUTE_CACHE.clear()
                _PLAN_ROUTE_CACHE[_ck] = _cached
            if _cached == "plan-error-old":
                cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
                sql_run, params_run, route = (built["fallback_sql"], built["fallback_params"],
                                              "plan-error-old")
            elif _cached == "old-fast":
                sql_run, params_run, route = built["fallback_sql"], built["fallback_params"], "old-fast"
            elif _cached == "old":
                results = _window_shortcut(cur, built, top_k, offset, _sink)
                if results is not None:
                    route = _sink.get("route", "window")
                else:
                    sql_run, params_run, route = (built["fallback_sql"], built["fallback_params"],
                                                  "plan-guard-old")
            else:
                route = "split-long"

        try:
            cur.execute(sql_run, params_run)
            results = [dict(row) for row in cur.fetchall()]
        except (psycopg2.ProgrammingError, psycopg2.InternalError) as _e_split:
            # 2611269944：psycopg2 2.9.12 里「事务已中止」(InFailedSqlTransaction) 是 InternalError 的子类，
            # 不是 ProgrammingError —— 只接 ProgrammingError 的退路接不住它（主控验收时查到的缺陷）。
            if route in ("old", "old-short", "plan-guard-old", "old-fast", "plan-error-old"):
                cur.close()
                raise
            _first = str(_e_split).strip().splitlines()[0][:180] if str(_e_split).strip() else ""
            logger.warning(
                "[2611269917] 新语句形态 %s 执行失败，退回旧语句（回滚后执行旧语句，本条会慢，但不吞异常）: %s",
                route, _first,
            )
            # psycopg2：一条语句出错后事务即中止，不回滚后面任何语句都会被拒（2611269917 修）
            conn.rollback()
            # 2611269944：回滚会撤掉先前 SET 的语句超时 —— 退路之前必须重设，否则退路本身没预算
            _restore_statement_timeout(conn)
            cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
            cur.execute(built["fallback_sql"], built["fallback_params"])
            results = [dict(row) for row in cur.fetchall()]
            route = "fallback-old"
    cur.close()
    if route_sink is not None:
        route_sink["route"] = route

    for r in results:
        r["source"] = "pg_fts"
        r.setdefault("final_score", round(float(r.get("rank", 0.0) or 0.0), 4))
        r.setdefault("vec_score", 0.0)
        r.setdefault("fts_score", round(float(r.get("rank", 0.0) or 0.0), 4))
        r.setdefault("snippet", str(r.get("content", ""))[:150])

    # task 2612121932：一跳扩展的标注与向量轨同一口径（从前全文轨没有标注段）。
    # 开关关着时不走到这里、不多发查询。
    if graph_expand and results:
        from nexusos_mem import relation as _relation
        _edges = _relation.superseded_guidance_in_batch(conn, [r["id"] for r in results])
        for row in results:
            _e = _edges.get(row["id"])
            if _e:
                row["superseded_by_new"] = _e
                _exp = row.get("explain") or {}
                _exp["graph_edge"] = "supersedes_in"
                row["explain"] = _exp
    return results


# ---------------------------------------------------------------------------
# 纯 FTS 降级（embedding 未就绪 / 编码不可用时）
# ---------------------------------------------------------------------------

FTS_FALLBACK_MARGIN_ENV = "NEXUS_FTS_FALLBACK_MARGIN"
FTS_FALLBACK_MARGIN_DEFAULT = 40


def _fts_fallback_margin() -> int:
    """降级检索在「偏移 + 条数」之外多取的余量：缺省 40 条，环境变量可以调。

    环境变量里填负数按 0 算（不少取也不多取），填的不是整数用缺省值——
    降级路径不该因为一个配置写错而整条不可用。
    """
    raw = (os.environ.get(FTS_FALLBACK_MARGIN_ENV) or "").strip()
    if not raw:
        return FTS_FALLBACK_MARGIN_DEFAULT
    try:
        return max(0, int(raw))
    except ValueError:
        logger.warning("降级检索的余量配置 %s=%r 不是整数，按缺省 %d 条算",
                       FTS_FALLBACK_MARGIN_ENV, raw, FTS_FALLBACK_MARGIN_DEFAULT)
        return FTS_FALLBACK_MARGIN_DEFAULT


def fts_fallback_search(
    conn,
    query: str,
    include_failed: bool = False,
    top_k: int = 5,
    knowledge_type: Optional[str] = None,
    project: Optional[str] = None,
    tag: Optional[str] = None,
    offset: int = 0,
    core_only: bool = False,
    pool: str = "all",
) -> List[dict]:
    """embedding 全表缺失时的降级路径：纯 PG FTS + ILIKE（task 253 清理）。

    task 245 zvec 已退役、task 253 pgvector_search 已是主路。本函数仅在
    knowledge 表尚无任何 embedding（冷启动/迁移中）时兜底；主路 PG 超时时也从这里降级重试。

    先多取一段余量，对取回的全部行做校准平移并排序，再切出要的那一页——窗口内的候选
    不会被原始名次提前截掉。这里的保证弱于主路：余量窗口之外仍然可能漏。
    """
    window = offset + top_k + _fts_fallback_margin()
    results = pg_fts_search(
        conn, query, top_k=window,
        knowledge_type=knowledge_type, project=project, tag=tag, offset=0,
        core_only=core_only, pool=pool, include_failed=include_failed,
    )
    for row in results:
        apply_calibration(row)
    results.sort(key=lambda x: float(x.get("final_score", 0.0) or 0.0), reverse=True)
    return results[offset:offset + top_k]
