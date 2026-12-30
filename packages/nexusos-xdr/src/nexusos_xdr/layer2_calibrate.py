#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""layer2_calibrate.py — Task406: Layer2 校准反馈层。

收集结果（apply_attempt 预测 vs apply_outcome / knowledge.outcome 真实）→ 偏差量化 →
由一条经验的全部偏差一次算出校准权重 → 影响 search 排序。

直接运行这个文件默认只预演、不写库，--write 才写。
不改 A-Z 字母值，只在排序层乘法叠加 calibration_weight。
"""
import argparse
import csv
import logging
from collections import defaultdict

import psycopg2

logger = logging.getLogger(__name__)

DB = "nexus_mem"
CALIB_MIN = 0.1
CALIB_MAX = 2.0
# 2611230871：退役阈值与下限拉开——权重可低于 0.4，但退役要满足三个条件（见 consolidate_expired）
RETIRE_WEIGHT = 0.4
MIN_RESULTS_FOR_RETIRE = 5
# 2611192127 #973: inferred_apply（expire 推断套用）弱正档位——推导见 quantify_deviation
INFERRED_WEAK_POSITIVE = 0.2
# 先验条数：算平均偏差时分母多加这么多条「中性结果」。结果少时先验占大头，权重靠近 1.0；
# 结果越多先验越不重要，权重才越远离 1.0
PRIOR_RESULTS = 2.0
# 新旧权重相差不超过这个数就不写库：同一份数据重跑必须零写入
WEIGHT_CHANGE_EPSILON = 0.001
TOP_CHANGES_SHOWN = 50
HISTOGRAM_BINS = (
    (0.4, "<0.4"),
    (0.7, "0.4–0.7"),
    (0.9, "0.7–0.9"),
    (1.1, "0.9–1.1"),
    (1.5, "1.1–1.5"),
    (CALIB_MAX, "1.5–2.0"),
)


def _get_conn():
    return psycopg2.connect(f"dbname={DB}")


def collect_outcomes() -> list:
    """收集每条经验的每一个结果事件，供重算权重用。

    为什么不再「每条经验只取最近一对」：只看最后一个结果、再在旧权重上加一步，
    同一条结果就会每 6 小时被重复学一次，直到顶到上限。这里把全部结果一次拿出来，
    交给 recompute_weight 算清。

    结果有两个来源：
      1. 显式回填行：apply_outcome（真实结果）按 apply_attempt_id 连回它的 apply_attempt（预测）。
      2. 推断套用：expire 把结果直接写在 knowledge.outcome、不落 apply_outcome 行，
         从 knowledge 表补读；已有显式回填行的经验不走这一支。

    过滤条件一条不动：无效占位（apply_attempt_id=0）、测试账号、待回填（pending）、
    不适用（not_applicable）、空结果都不算结果。

    Returns:
        [{exp_id, pred_seq, pred_uncertainty, outcome}, ...]（同一条经验可以有多行）
    """
    conn = _get_conn()
    cur = conn.cursor()
    try:
        cur.execute("""
            SELECT
                ao.target_id AS exp_id,
                aa.detail->>'seq' AS pred_seq,
                aa.detail->>'uncertainty' AS pred_uncertainty,
                ao.detail->>'result' AS outcome_result
            FROM agent_activity ao
            JOIN agent_activity aa
                ON aa.id::text = ao.detail->>'apply_attempt_id'
                AND aa.action = 'apply_attempt'
            WHERE ao.action = 'apply_outcome'
              AND ao.target_id IS NOT NULL
              -- Task516: 过滤测试污染——apply_attempt_id=0 是无效占位（真实回填必有有效 aa_id）
              AND COALESCE(ao.detail->>'apply_attempt_id', '0') != '0'
              -- Task516: 已知测试 agent 不参与校准（q2-verify 曾致 47 条全 pending 假配对）
              AND ao.agent_id NOT IN ('q2-verify', 'test-400', 'test-400-final')
              -- Task581: pending 是 Task412 通电占位非真实结果，滤出配对（与第二分支对齐，
              -- 08-19 审计实测 62 条 pending 假配对曾由此进入校准）
              -- Task984: not_applicable 同理滤出——评审裁定非真套用，不产出校准信号
              AND COALESCE(ao.detail->>'result', '') NOT IN ('pending', '', 'not_applicable')
            UNION ALL
            -- Task532 P-s3: inferred_apply 路径——expire 直接 UPDATE knowledge.outcome
            -- 不写 apply_outcome 行，显式回填配不到。从 knowledge 表补读（有 outcome
            -- 且无显式回填行的 exp，与 apply_attempt 按 exp 连接）
            SELECT
                k.id AS exp_id,
                aa.detail->>'seq' AS pred_seq,
                aa.detail->>'uncertainty' AS pred_uncertainty,
                k.outcome AS outcome_result
            FROM knowledge k
            JOIN agent_activity aa
                ON aa.target_id = k.id
                AND aa.action = 'apply_attempt'
            WHERE k.outcome IS NOT NULL
              AND k.outcome NOT IN ('pending', '')
              AND NOT EXISTS (
                  SELECT 1 FROM agent_activity ao2
                  WHERE ao2.action = 'apply_outcome'
                    AND ao2.target_id = k.id
                    AND COALESCE(ao2.detail->>'apply_attempt_id', '0') != '0'
                    AND ao2.agent_id NOT IN ('q2-verify', 'test-400', 'test-400-final')
              )
        """)
        rows = cur.fetchall()
        return [{
            "exp_id": exp_id,
            "pred_seq": seq or "",
            "pred_uncertainty": unc or "M",
            "outcome": result or "pending",
        } for exp_id, seq, unc, result in rows]
    finally:
        cur.close()
        conn.close()


def quantify_deviation(pred_seq: str, pred_uncertainty: str, outcome: str) -> float | None:
    """偏差量化。

    返回 None = 显式跳过（无校准信号）：uncertain/pending/未知枚举。
    调用方 run() 对 None 计数留痕，不再混入 0.0 被静默丢弃（2611192127 #973）。

    偏差值：
      -1.0 = 假阳性（推荐套用但 outcome=failed）
      -0.5 = 假阴性（没推荐但 outcome=success）
      +1.0 = 正确（outcome=success + 推荐 L）
      +0.5 = 正确偏保守（outcome=success + 推荐 M）
      +0.3 = 弱正（outcome=partial，Task532 P-s2）
      +0.2 = 弱正·推断套用（outcome=inferred_apply，2611192127 #973）
      None = 显式跳过（uncertain/pending/未知枚举）

    inferred_apply=+0.2 推导：success 族实测偏差恒 0.5（baseline-before.json
    544 条，std=0）；inferred 由 expire_stale_pendings 按命中≥INFER_MIN_HITS
    推断产出，证据强度低于真实回填 → 取 0.5×0.4 保守系数=0.2，同时满足三条
    硬约束：严格低于 partial 0.3、严格大于 0、0.1 步进档内最大的子 partial 档。
    权重由 recompute_weight 把全部偏差一次算出并夹在 [CALIB_MIN, CALIB_MAX]，
    不动阈值逻辑（2611192127 当时按单步夹逼做的收敛仿真留档在该任务
    output/files/adv-clamp-sim.json）。

    pred 推荐 = uncertainty in (L, M)（低中不确定=倾向推荐）
    pred 不推荐 = uncertainty = H（高不确定=倾向不推荐）

    输入归一化：outcome 首尾空白剔除；uncertainty 空白剔除+大写化（" m "→"M"）。
    大小写混合 outcome（"Success"）不升格为 success——按未知枚举显式跳过
    （保守：脏值不产生校准信号，但计数留痕可观测）。
    """
    pred_uncertainty = (pred_uncertainty or "").strip().upper() or None
    outcome = (outcome or "").strip()
    is_recommended = pred_uncertainty in ("L", "M", None)
    outcome_success = outcome in ("success", "likely_success")
    outcome_failed = outcome in ("failed",)

    if outcome_failed and is_recommended:
        return -1.0  # 假阳性：推荐了但失败
    if outcome_success and not is_recommended:
        return -0.5  # 假阴性：没推荐但成功
    if outcome_success and is_recommended:
        if pred_uncertainty == "M":
            return 0.5  # 正确偏保守
        return 1.0  # 正确
    if outcome == "partial":
        return 0.3  # Task532 P-s2: partial=弱正信号（原落 0.0 是校准盲区——套用部分成功也是信号）
    if outcome == "inferred_apply":
        return INFERRED_WEAK_POSITIVE  # 2611192127 #973: 推断套用=弱正（推导见 docstring）
    return None  # uncertain/pending/未知枚举：显式跳过，由 run() 计数留痕


def recompute_weight(deviations) -> float:
    """由一条经验的全部偏差一次算出校准权重（纯函数，不读库）。

    为什么这样算：旧做法每轮在当前值上加一步，结果数不变权重也会一路爬到上限。
    这里改成「平均偏差 + 先验」：
      - 没有结果时均值是 0，权重是 1.0（不确定）；
      - 结果越多，先验占比越小，权重才越远离 1.0；
      - 正负结果相抵时均值是 0，证据矛盾就回到不确定，而不是看谁排在最后。
    正负两侧分别按到上限、下限的距离等比拉伸，所以结果恒落在 [CALIB_MIN, CALIB_MAX]。
    """
    mean = sum(deviations) / (len(deviations) + PRIOR_RESULTS)
    if mean >= 0:
        weight = 1 + (CALIB_MAX - 1) * mean
    else:
        weight = 1 + (1 - CALIB_MIN) * mean
    return round(weight, 3)


def run(exp_ids=None, write: bool = True) -> dict:
    """按全部结果重算校准权重，返回统计。

    定时任务每 6 小时调一次，所以必须幂等：新权重与库里现值相差不超过
    WEIGHT_CHANGE_EPSILON 就不写，同一份数据跑多少遍权重都一样。

    exp_ids 给了就只算这几条经验（小范围试用）；write=False 只算不写。
    返回里 calibrated 是真正写库的条数（预演时恒为 0），would_change 是算出来需要变的条数，
    changes 按变动幅度从大到小排。
    """
    events = collect_outcomes()
    by_exp = defaultdict(list)
    for event in events:
        by_exp[event["exp_id"]].append(event)
    if exp_ids:
        wanted = set(exp_ids)
        by_exp = {exp_id: evs for exp_id, evs in by_exp.items() if exp_id in wanted}

    stats = {
        "results": sum(len(evs) for evs in by_exp.values()),
        "experiences": len(by_exp),
        "signaled_experiences": 0,
        "no_signal_experiences": 0,
        "uncertain_skipped": 0,
        "inferred_signaled": 0,
        "would_change": 0,
        "calibrated": 0,
        "unchanged": 0,
        "missing": 0,
        "dry_run": not write,
        "changes": [],
    }
    plans = []
    for exp_id in sorted(by_exp):
        deviations = []
        inferred = 0
        for event in by_exp[exp_id]:
            deviation = quantify_deviation(
                event["pred_seq"], event["pred_uncertainty"], event["outcome"])
            if deviation is None:
                stats["uncertain_skipped"] += 1
                logger.info(f"Layer2: exp[{exp_id}] outcome={event['outcome']!r} 无校准信号，显式跳过")
                continue
            deviations.append(deviation)
            if event["outcome"] == "inferred_apply":
                inferred += 1
        if not deviations:
            stats["no_signal_experiences"] += 1
            continue
        stats["signaled_experiences"] += 1
        stats["inferred_signaled"] += inferred
        plans.append((exp_id, recompute_weight(deviations), len(deviations)))

    conn = _get_conn()
    cur = conn.cursor()
    try:
        current = {}
        if plans:
            cur.execute(
                "SELECT id, calibration_weight FROM knowledge WHERE id = ANY(%s)",
                ([plan[0] for plan in plans],))
            current = {row[0]: float(row[1] or 1.0) for row in cur.fetchall()}
        for exp_id, new_weight, signal_count in plans:
            if exp_id not in current:
                stats["missing"] += 1
                continue
            old_weight = current[exp_id]
            if abs(new_weight - old_weight) <= WEIGHT_CHANGE_EPSILON:
                stats["unchanged"] += 1
                continue
            stats["changes"].append({
                "exp_id": exp_id, "old": old_weight, "new": new_weight, "signals": signal_count})
        stats["changes"].sort(key=lambda c: (-abs(c["new"] - c["old"]), c["exp_id"]))
        stats["would_change"] = len(stats["changes"])
        if write and stats["changes"]:
            for change in stats["changes"]:
                cur.execute(
                    "UPDATE knowledge SET calibration_weight = %s, updated = NOW() WHERE id = %s",
                    (change["new"], change["exp_id"]))
                logger.info(
                    f"Layer2: exp[{change['exp_id']}] calibration_weight "
                    f"{change['old']:.3f} → {change['new']:.3f} (signals={change['signals']})")
            conn.commit()
            stats["calibrated"] = len(stats["changes"])
    finally:
        cur.close()
        conn.close()

    logger.info(
        f"Layer2: 结果事件 {stats['results']} 条 / 经验 {stats['experiences']} 条 / "
        f"需变动 {stats['would_change']} 条 / 写库 {stats['calibrated']} 条"
        f"{'' if write else '（预演）'}")
    return stats


def _histogram(weights) -> dict:
    """把一组权重按固定分档计数（档名见 HISTOGRAM_BINS，末档含上限）。"""
    counts = {label: 0 for _, label in HISTOGRAM_BINS}
    for weight in weights:
        for upper, label in HISTOGRAM_BINS:
            if weight < upper:
                counts[label] += 1
                break
        else:
            counts[HISTOGRAM_BINS[-1][1]] += 1
    return counts


def load_all_weights(cur) -> dict:
    """读全库当前的 (id, calibration_weight)。直方图和回滚导出共用这一次读取。

    权重按数据库给的文本原样返回、不做浮点格式化：回滚导出要能一字不差地盖回去。
    """
    cur.execute("SELECT id, calibration_weight::text FROM knowledge ORDER BY id")
    return {row[0]: row[1] for row in cur.fetchall()}


def export_weights_csv(path: str, weights: dict) -> int:
    """把全库当前权重写成 CSV（表头 id,calibration_weight），供回滚。

    空值写成空格子而不是 1.0：回滚时要把「原本是空」也恢复成空。
    返回写出的数据行数。
    """
    with open(path, "w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["id", "calibration_weight"])
        for exp_id, weight in weights.items():
            writer.writerow([exp_id, "" if weight is None else weight])
    return len(weights)


def print_report(stats: dict, weights_before: dict) -> None:
    """把一次重算打印成报告。预演和写库用同一份。

    先说会动多少条，再列变动最大的前几条，最后给改前改后的分布——
    判断「权重还顶不顶在上限」看的就是这张直方图。直方图口径固定为全库，
    改后 = 全库现值换成这次算出的新值。
    """
    after = dict(weights_before)
    for change in stats["changes"]:
        after[change["exp_id"]] = change["new"]
    def as_float(weight):
        return float(weight) if weight not in (None, "") else 1.0

    hist_before = _histogram([as_float(w) for w in weights_before.values()])
    hist_after = _histogram([as_float(w) for w in after.values()])

    print(f"Layer2 校准权重重算 · {'写库' if not stats['dry_run'] else '预演（不写库）'}")
    print(f"直方图口径：全库 knowledge 行 {len(weights_before)} 条")
    print(f"结果事件 {stats['results']} 条，涉及经验 {stats['experiences']} 条"
          f"（有信号 {stats['signaled_experiences']} 条，无信号 {stats['no_signal_experiences']} 条）；"
          f"无信号跳过的结果 {stats['uncertain_skipped']} 条，推断套用弱正 {stats['inferred_signaled']} 条")
    print(f"会变动的经验：{stats['would_change']} 条"
          f"（已写库 {stats['calibrated']} 条，未变动 {stats['unchanged']} 条，"
          f"库里已无此行 {stats['missing']} 条）")
    shown = stats["changes"][:TOP_CHANGES_SHOWN]
    if len(stats["changes"]) > len(shown):
        print(f"按变动幅度取前 {TOP_CHANGES_SHOWN} 条（共 {len(stats['changes'])} 条）")
    print("exp_id          旧值      新值      信号数")
    for change in shown:
        print(f"{change['exp_id']:<15} {change['old']:<9.3f} {change['new']:<9.3f} {change['signals']}")
    print("分布直方图（改前 → 改后）")
    for _, label in HISTOGRAM_BINS:
        print(f"  {label:<10} {hist_before[label]:>8} → {hist_after[label]:>8}")


def _parse_ids(text: str, parser) -> list:
    """把 --ids 的逗号串解析成整数列表。写了却解析不了就直接报错，不猜。"""
    try:
        return [int(part) for part in text.split(",") if part.strip()]
    except ValueError:
        parser.error(f"--ids 只能是逗号分隔的经验编号，收到：{text}")


def flag_needs_review():
    """Task407 项1: 软凭据 Layer2 抽查——calibration_weight < 0.5 的经验标 needs-review。

    不自动删（D15），只加 tags 'needs-review' 供 search 返回时 warning。
    返回标记数。
    """
    conn = _get_conn()
    cur = conn.cursor()
    try:
        # 查 calibration_weight < 0.5 且未 deprecated 且未标 needs-review
        cur.execute("""
            SELECT id FROM knowledge
            WHERE calibration_weight < 0.5
              AND COALESCE(deprecated, FALSE) = FALSE
              AND superseded_by IS NULL
              AND NOT 'needs-review' = ANY(COALESCE(tags, ARRAY[]::text[]))
        """)
        ids = [row[0] for row in cur.fetchall()]
        if not ids:
            return {"flagged": 0, "ids": []}

        # 批量加 tags 'needs-review'
        for kid in ids:
            cur.execute("""
                UPDATE knowledge
                SET tags = array_append(COALESCE(tags, ARRAY[]::text[]), 'needs-review'),
                    updated = NOW()
                WHERE id = %s
            """, (kid,))
        conn.commit()
        logger.info(f"Layer2 软凭据抽查: {len(ids)} 条经验标 needs-review (calibration<0.5)")
        return {"flagged": len(ids), "ids": ids}
    except Exception as e:
        logger.warning(f"Layer2 flag_needs_review 失败: {e}")
        conn.rollback()
        return {"flagged": 0, "error": str(e)}
    finally:
        cur.close()
        conn.close()


def consolidate_expired(dry_run: bool = True):
    """Task407 项2: Mem0 式经验淘汰 v2（2611230871 改造：三条件 + 预演默认）。

    淘汰三条件（缺一不可）：
    1. calibration_weight < RETIRE_WEIGHT(0.4)
    2. 真实结果数（agent_activity 里 outcome∈success/failed/partial）≥ MIN_RESULTS_FOR_RETIRE(5)
    3. COALESCE(deprecated,FALSE)=FALSE 且 superseded_by IS NULL（只处理活的）

    退役动作：标 deprecated=TRUE + agent_activity 追加 retire_by_calib 留痕（权重/结果数/规则）。
    恢复办法：UPDATE knowledge SET deprecated=FALSE, calibration_weight=1.0, updated=NOW() WHERE id=…；
              再追加一行 agent_activity（action=unretire, detail 记恢复原因）——可逆。

    dry_run=True（默认）：只算不写，输出会退条数、结果数分布、前 20 条清单。
    出错时返回的键和成功时一样全（计数为 0）并多一个 error：调用方不用先判断形状再去读数。
    """
    conn = _get_conn()
    cur = conn.cursor()
    try:
        cur.execute("""
            SELECT k.id, k.title, k.calibration_weight,
                   (SELECT count(*) FROM agent_activity a
                    WHERE a.target_id = k.id AND a.action = 'apply_attempt'
                      AND a.outcome IN ('success','failed','partial')) AS real_results
            FROM knowledge k
            WHERE k.calibration_weight < %s
              AND COALESCE(k.deprecated, FALSE) = FALSE
              AND k.superseded_by IS NULL
        """, (RETIRE_WEIGHT,))
        candidates = [{"id": r[0], "title": r[1], "weight": float(r[2] or 1.0),
                       "results": int(r[3] or 0)} for r in cur.fetchall()]
        eligible = [c for c in candidates if c["results"] >= MIN_RESULTS_FOR_RETIRE]
        ineligible_low_results = [c for c in candidates if c["results"] < MIN_RESULTS_FOR_RETIRE]

        if not dry_run:
            for c in eligible:
                cur.execute(
                    "UPDATE knowledge SET deprecated = TRUE, updated = NOW() WHERE id = %s",
                    (c["id"],))
                cur.execute(
                    "INSERT INTO agent_activity (agent_id, action, target_type, target_id, detail) "
                    "VALUES ('auto', 'retire_by_calib', 'knowledge', %s, %s::jsonb)",
                    (c["id"],
                     '{"rule": "2611230871", "action_short": "retire_by_calib", "weight": ' + str(c["weight"]) +
                     ', "results": ' + str(c["results"]) +
                     ', "note": "权重低于退役阈值且结果数达标，标废弃可逆"}'))
            conn.commit()

        if eligible:
            logger.info(f"Layer2 退役预演/执行: 会退 {len(eligible)} 条（结果数不足被挡 {len(ineligible_low_results)} 条）")
        return {
            "dry_run": dry_run,
            "candidates_below_threshold": len(candidates),
            "would_retire": len(eligible),
            "blocked_low_results": len(ineligible_low_results),
            "top20": [{"id": c["id"], "title": (c["title"] or "")[:50],
                       "weight": round(c["weight"], 3), "results": c["results"]}
                      for c in sorted(eligible, key=lambda x: x["weight"])[:20]],
        }
    except Exception as e:
        logger.exception("Layer2 consolidate_expired 失败")
        conn.rollback()
        return {
            "dry_run": dry_run,
            "candidates_below_threshold": 0,
            "would_retire": 0,
            "blocked_low_results": 0,
            "top20": [],
            "error": str(e),
        }
    finally:
        cur.close()
        conn.close()


def run_full():
    """跑完整 Layer2 + 抽查 + 退役预演（供 crucible 定时任务调用）。

    退役只预演：真退役要用户点头，这里不提供打开它的入口。
    """
    return {
        "calibration": run(),
        "needs_review": flag_needs_review(),
        "consolidation": consolidate_expired(dry_run=True),
    }


def main(argv=None) -> int:
    """命令行入口：默认预演，--write 才写库。返回退出码。"""
    parser = argparse.ArgumentParser(
        description="Layer2 校准权重重算：由每条经验的全部结果一次算出权重。")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="只算不写（默认）")
    mode.add_argument("--write", action="store_true", help="把算出的新权重写进库")
    parser.add_argument("--ids", default="", help="只处理这几条经验，逗号分隔，例如 1,2,3")
    parser.add_argument("--export-csv", metavar="PATH",
                        help="把全库当前 (id, calibration_weight) 导出成 CSV，供回滚")
    args = parser.parse_args(argv)
    exp_ids = _parse_ids(args.ids, parser)
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")

    conn = _get_conn()
    try:
        cur = conn.cursor()
        weights_before = load_all_weights(cur)
        cur.close()
    finally:
        conn.close()

    if args.export_csv:
        exported = export_weights_csv(args.export_csv, weights_before)
        print(f"已导出当前全部权重 {exported} 行 → {args.export_csv}")

    stats = run(exp_ids=exp_ids, write=args.write)
    print_report(stats, weights_before)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
