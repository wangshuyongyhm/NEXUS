#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""UserPromptSubmit hook: 每轮注入交互铁律提醒（防"规则存在≠执行"）。

触发：用户每次提交 prompt 时。
机制：输出 hookSpecificOutput.additionalContext 注入 conversation，提醒主控本轮：
  1. 动手前过 §0 分流（查 MEM / 图谱 / 子 Agent）
  2. 高风险决策时（报完成/选方向/改范围/kill/被纠偏）带【认知四象限·证据绑定版】；
     每次回复带【待决事项】
  3. 带新意图的消息追加「先复述再动」三行复述提醒

2026-08-05 固化：ZCode 缺 hermes turn_context 的每轮注入机制，
交互铁律全靠 AGENTS.md 文字（=0 约束力）。本 hook 补齐。
2026-08-05 修正：systemMessage 不在 ZCode hook output schema（strict），
改用 additionalContext（官方规范）。
2026-12-07（2612041629）：意图提醒从「十个关键词命中才注入」（近 14 天实测只
覆盖 58/376 条人工消息）改为「凡带新意图的消息都注入」。
2026-12-07（2612041633 红队修正）：三种豁免从「包含即豁免」改成「整条消息
恰好是」（去首尾空白与末尾标点整条匹配）——旧版被红队攻出三处漏判：退出词
子串豁免整条（「继续既定执行，但把范围改成只做文档部分」）、字数阈值吞掉真
指令（「把服务重启了」）、先判短回复吞掉选项后的追加指令（「1。另外把 X 删
了」）。宁可多提醒一次（模型自己判断没有分叉就直接做），不漏掉一条真指令。
2026-12-07（2612041636 红队第二轮）：新增第四种豁免「整条恰好是一句放行」
（放行词表+三类放行句式，锚定整条）；归一化剥除表去掉问号。
2026-12-07（2612072057 红队第三轮）：放行判定从「背句子」（词表+三条句式，
自拟 27 句口语漏 14、繁体 0 覆盖）改成「按成分消费整条消息」——归一化后的
消息必须被「选项前缀→应答前缀→主语→方式→动作→语气」依次全部消费完才算
纯放行，剩一个字都注入；归一化新增繁到简字符映射（只映射词表用到的字，
测试钉住映射表完整性）。判定代码不使用无界通配（测试钉住）。
2026-12-07（2612072064 红队第四轮修正）：补三十四句口语用到的词（应和词、语气词、
「去 + 动作」「动作 + 起来」、英文封闭词）；同形声明表按系统简到繁转换的普查结果改正
（办、样、项、计、划、呗有繁体写法，原先错登成同形），繁体映射补全并收进一对多的写法
（幹/乾、麼/麽、妳）；语料加了繁体孪生句。普查表与孪生语料由 gen_goahead_twin.py 生成
入库，测试只读数据文件。
2026-12-07（2612072068 微修）：只有应答词与语气词、没有动作词的消息算应答（中英文），
原先只在整条的应答词表里的中文词并进应答前缀；繁体映射补 畫/準/喲/嘍/噠/囉/罷，语气词补
哟、唷、噢、喔、啰、喽、哒、罢。
2026-12-08（2612072069）：「不用」后面直接跟别的成分（中间没有语气词、也没有分隔符）不算放行——
是叫停、否决；后面是语气词、分隔符，或者什么都不跟，照旧算应答。
"""
from __future__ import annotations

import json
import re
import sys
import unicodedata
from datetime import datetime

# Task1541 D 件：当前时间注入——hook context 的 currentDate 无时分，主控曾
# 提前 2h 宣布"14:00 已到"（时间感知漂移两次实锤）。每轮注入 YYYY-MM-DD HH:MM。
NOW_PREFIX = f"⏰ 当前本地时间 {datetime.now():%Y-%m-%d %H:%M}（以本行为准，勿凭记忆推时刻）"

# 极简提醒（每轮注入，控制 <350 字符避免 context 膨胀）
REMINDER = """🔴 本轮强制（_shared.md §交互铁律）：
1. 动手前过 §0 分流：查 MEM 了吗？该用图谱用了吗？该派子 Agent 派了吗？
2. 报完成/选方向/改范围/kill/被纠偏时必含【认知四象限·证据绑定版】；每次回复带【待决事项】（无待决就写「本次无待决」）
3. 一次只问一个问题（AskUserQuestion 单 question）
4. 改文件前 POST /session/op-log 声明意图
5. 子 Agent 只调研不改代码（代码走 dispatch）
6. 遇问题先搜 MEM(:11537/search 带 agent_id)，禁凭记忆干(B4)"""

# 高危模式（现有）
HIGH_RISK_KEYWORDS = ["继续", "全自动", "LOOP", "全面", "彻底"]

# Task452 铁律1：意图性指令词（易被当"全自动推进免提问例外"扩大解释）。
# 保留：命中这些词的消息直接算带意图，不再走豁免判定。
INTENT_KEYWORDS = [
    "推实施", "推进", "做完", "搞定", "落盘", "收工", "今天先这样",
    "下一步", "然后", "接着",
]

# 退出词豁免表（_shared.md §3）：整条消息恰好是退出词（可带末尾标点）才豁免——
# 方案已 95% 确认过；退出词后面跟着任何别的内容都算有新意图。
EXIT_PHRASES = {"全自动推进", "继续既定执行"}

# 应答词豁免表：整条消息恰好是一个应答或确认（含常见变体与末尾标点）才豁免。
# 整理成一处常量，加变体只改这里。
# 👍/👌：单独一条表情就是放行/应答（2612072057 任务书点名）；
# 后面跟任何内容走放行判定的成分消费，剩下就注入。
ACK_WORDS = {
    "好", "好的", "对", "是", "可以", "行", "继续", "ok", "okay",
    "开始", "同意", "批准", "收到", "知道了", "明白", "谢谢", "不用", "没问题",
    "👍", "👌",
}

# ══════════════════════════════════════════════════════════════════
# 放行判定（2612072057）：按成分消费整条消息。
# 一条消息归一化之后，必须被下面几类成分按顺序全部消费完才算纯放行：
#   选项前缀（可省，只在最前）→ 应答前缀（可重复可省）→ 主语（可省）
#   → 方式（可重复可省）→ 动作（必有，只一次；「开始」后可再接一个动作词）
#   → 语气（可重复可省）
# 成分之间只允许逗号（中英文）、顿号、空白；空白在匹配前去掉。
# 词表收录标准：单独说出来只能是放行或应答。每个词后面是收录理由。
# 给词表加词时：用到的每个汉字要么在 _T2S_MAP 的繁体映射里、要么在
# _SAME_FORM_HANZI 声明表里，否则结构测试不过。
# ══════════════════════════════════════════════════════════════════

# 应答前缀：对主控提议的应和，本身不带任何内容
_GOAHEAD_ACK = (
    "好嘞",  # 应和语气词
    "好的", "好", "行吧", "行", "可以", "可以的", "嗯", "对", "是",  # 常见应和（「可以的」带个「的」仍是应和）
    "成", "得嘞", "好咧", "嗯呐",  # 口语应和，单独说出来只是「同意」
    "没问题", "收到", "知道了", "明白", "同意", "批准", "谢谢", "不用", "继续",  # 原先只在整条的应答词表里；并进来，「收到，开始」才算放行
    "那就", "那",  # 承接连词，单独说是「那就这样吧」的省略
    "这样",  # 「这样就…」的省略应和
    "你定",  # 把决定权交给主控，本身是应答
    "ok", "okay",  # 英文应和
    "👍", "👌",  # 表情应和
)
# 主语：点明执行者，不带内容
_GOAHEAD_SUBJECT = (
    "我们",  # 「我们开始吧」
    "大家", "一起", "大家一起",  # 「大家开始吧」「一起上吧」：点明一起动手，不带内容
    "你",  # 「你先开始吧」
)
# 方式：怎么开始，不带新内容（「不用问了」类是撤销提问请求，不是新指令）
_GOAHEAD_MANNER = (
    "按这个方案", "照这个方案",  # 点名方案
    "就按这个", "就照这个", "按这个", "照这个",  # 按现有方案
    "按你说的", "照你说的", "按您说的",  # 按主控说的
    "按方案", "按计划",  # 按既定计划
    "就这样", "就这么", "这么",  # 维持现状做法（「那就这么办」）
    "就",  # 「就干吧」：裸的「就」只是承接，后面必须跟动作词
    "赶紧",  # 「赶紧开始吧」：只说节奏，不带内容
    "去",  # 「去执行」「去办吧」：后面必须跟动作词，「去把服务停了」过不了
    "不用问了", "不用再问", "别问了", "无需再问",  # 撤销提问，不是新内容
    "直接", "马上", "先",  # 节奏副词
    "照", "按",  # 「照做」「按…」的最简写法
)
# 动作：放行句的谓语，必须有且只出现一次
_GOAHEAD_ACTION = (
    "开始执行", "开始做",  # 「开始」后接动作词的合法连写（唯一例外）
    "开始", "执行", "做", "干", "上", "来", "办",
    "整", "搞", "开干", "开整", "开搞", "搞起", "走起", "整起", "动手", "动起来", "做起来",
    # 「开搞」「整起」「动起来」「做起来」是开动的口语说法；「去」在方式表里
    "改",  # 「你改吧」——用户放行的原话（会话日志 2612070916，12-07）；带了对象的「改规则」仍注入
)
# 语气与体貌：句末语气词
_GOAHEAD_TONE = ("吧", "啊", "呀", "呗", "啦", "了", "哈", "哦", "咯", "哟", "唷", "噢", "喔", "啰", "喽", "哒", "罢")
# 只由这些填充、承接词组成的消息不算应答：单独说没有「同意」的意思（「嗯嗯」「那就」「这样」）
_GOAHEAD_FILLERS = ("嗯", "那", "那就", "这样")

# 成分之间允许的分隔符（空白在匹配前已去掉）
_GOAHEAD_SEPARATORS = "，、,"

# 英文放行：整条小写去标点之后只能由这张封闭词表组成，且至少含一个动作词
_GOAHEAD_EN_WORDS = {
    "ok", "okay", "sure", "yes", "go", "ahead", "lets", "do", "it",
    "start", "begin", "proceed", "please", "you", "decide",
    "for", "on", "carry", "thing", "just", "approved",  # go for it / go on / carry on / sure thing / just do it / approved
    "👍", "👌",
}
_GOAHEAD_EN_ACTIONS = {"go", "start", "begin", "proceed", "do", "carry"}
# 英文「只有应答词」：整条只由这几个词组成、没有动作词时不注入（「approved」「sure thing」）
_GOAHEAD_EN_ACK_ONLY = {"ok", "okay", "sure", "yes", "approved", "thing"}

# 硬信号：命中任何一条一律不算纯放行（优先于成分消费）
_GOAHEAD_HARD_RE = re.compile(
    "[？?「」『』“”‘’\"'`（）()\\[\\]【】。；;：:…\n\r\t]"  # 问号/引号/括号/句内分隔
)
_GOAHEAD_INVISIBLE_CATEGORIES = ("Cf", "Cc", "Mn", "Me", "Cs")  # 零宽/控制/组合字符
_GOAHEAD_CN_MAX_CHARS = 16   # 归一化后超过 16 个字不可能是纯放行
_GOAHEAD_EN_MAX_WORDS = 6

# 选项前缀：只许出现在最前（「选 1，开始吧」）。与整条判定的 _OPTION_ANSWER_RE
# 同一套成分，这里只要开头一段；全部是有界字符类，不用无界通配。
_GOAHEAD_OPTION_PREFIX_RE = re.compile(
    "^(?:我选择|选(?:项|第)?|第)?(?:[0-9]+|[a-z]|[一二三四五六七八九十]+)(?:个|项)?"
)

# 繁到简映射：只映射放行判定各词表、选项前缀、退出词与应答词用到的字；
# 两张表的内容以 goahead_hanzi_survey.json（系统简到繁转换的普查结果）为准，
# 测试逐字核对；加词后先跑 gen_goahead_twin.py 重出普查表，再照着改这两张表。
_T2S_MAP = {
    "開": "开", "說": "说", "問": "问", "動": "动", "來": "来", "這": "这",
    "麼": "么", "麽": "么", "執": "执", "選": "选", "擇": "择", "們": "们",
    "對": "对", "幹": "干", "乾": "干", "繼": "继", "續": "续", "謝": "谢",
    "沒": "没", "馬": "马", "個": "个", "別": "别", "無": "无", "妳": "你",
    "辦": "办", "吶": "呐", "唄": "呗", "樣": "样", "緊": "紧", "計": "计",
    "趕": "赶", "項": "项", "劃": "划", "畫": "划", "進": "进", "題": "题",
    "準": "准", "噠": "哒", "喲": "哟", "囉": "啰", "嘍": "喽", "罷": "罢",
}
_T2S_TABLE = {ord(k): v for k, v in _T2S_MAP.items()}

# 简繁同形声明表：词表用到、简繁同一个字的汉字（登记即声明「不用映射」；
# 有繁体写法的字不在这里——它们由 _T2S_MAP 的值那一侧登记）
_SAME_FORM_HANZI = set(
    "好嘞的行吧可以嗯是那就定我先直接"
    "上按的照您方案就不用再需始做整搞"
    "起走手去改啊呀啦了第一二三四五六"
    "七八九十咧咯哈哦大家得成全到同意"
    "批推收既明白知自道唷喔噢"
)

# 先复述再动的三行复述提醒（意图性消息追加，控制 <200 字）
INTENT_REMINDER = (
    "\n🔴 意图提醒（先复述再动，不超过三行）：\n"
    "· 我理解的目标：一句话说清\n"
    "· 我不会做的：边界外的事\n"
    "· 需要你定的：没有就写「无」\n"
    "不足 95% 先问一个问题；没有分叉就直接做。"
)

# 选项回答：「1」「A」「我选择1」「选第二个」「选项B」这类只指选项的短句。
_OPTION_TOKEN = r"[0-9]+|[a-zA-Z]|[一二三四五六七八九十]+"
_OPTION_ANSWER_RE = re.compile(
    rf"^(?:我?选择\s*(?:第)?(?:{_OPTION_TOKEN})(?:个|项)?"
    rf"|选(?:项|第)?\s*(?:{_OPTION_TOKEN})(?:个|项)?"
    rf"|(?:第)?(?:{_OPTION_TOKEN})(?:个|项)?)$",
    re.IGNORECASE,
)

_STRIP_PUNCT = "，。！!,.、~～… 　"
# 问号（？?）不在剥除表里：「开始吧？」是在问，不是放行，不能归一化成「开始吧」


def _normalize(prompt: str) -> str:
    """整条匹配前的归一化：去首尾空白与末尾标点（连写多个都去掉），再做繁到简
    字符映射（2612072057：繁体「開始吧」与简体「开始吧」是同一条消息）。
    豁免只认「整条恰好是」，末尾标点不影响「是同一条消息」的判断。"""
    return prompt.strip().rstrip(_STRIP_PUNCT).translate(_T2S_TABLE)


def _is_exit_phrase(normalized: str) -> bool:
    """整条恰好是退出词才豁免；退出词后跟任何别的内容都算有新意图
    （红队 R5：「继续既定执行，但把范围改成只做文档部分」被旧版子串豁免整条）。"""
    return normalized in EXIT_PHRASES


def _is_ack(normalized: str) -> bool:
    """整条恰好是一个应答或确认才豁免——它是对主控的回应，没有新意图。"""
    return normalized.lower() in {w.lower() for w in ACK_WORDS}


def _is_option_answer(normalized: str) -> bool:
    """整条恰好是选项回答（「1」「A」「我选择1」「选第二个」）才豁免；
    选项后追加指令算有新意图（红队 R5：「1。另外把 X 删了」）。"""
    return bool(_OPTION_ANSWER_RE.match(normalized))


def _take(text: str, words) -> str | None:
    """从 text 开头吃掉词表里最长的命中词，返回剩下的部分；吃不到返回 None。"""
    for word in sorted(words, key=len, reverse=True):
        if text.startswith(word):
            return text[len(word):]
    return None


def _skip_separators(text: str) -> str:
    """吃掉成分之间允许的分隔符（逗号/顿号；空白在匹配前已去掉）。"""
    return text.lstrip(_GOAHEAD_SEPARATORS)


def _take_ack(text: str) -> str | None:
    """应答阶段吃词，两处不让它吃。

    同一位置上有更长的方式词时让给它（「不用问了直接做」里的「不用」不是应答）；
    「不用」后面直接跟着别的成分、中间没有语气词也没有分隔符时不算应答——「不用改」是叫停，不是放行
    （后面什么都不跟也算应答：「那就不用」）。
    """
    taken = _take(text, _GOAHEAD_ACK)
    manner = _take(text, _GOAHEAD_MANNER)
    if taken is not None and manner is not None and len(manner) < len(taken):
        return None
    if taken and text[: len(text) - len(taken)] == "不用":
        if taken[0] not in _GOAHEAD_SEPARATORS and _take(taken, _GOAHEAD_TONE) is None:
            return None
    return taken


def _consume_cn_goahead(text: str) -> bool:
    """中文放行：成分按「应答*（各可带语气*）→ 主语? → 方式* → 动作 → 语气*」依次全部消费完才放行；
    只有应答词与语气词、没有动作词的也算（应答不是指令）。

    动作的例外：「开始」后面可以再接一个动作词（「开始执行」「开始做」）；
    动作不许重复，所以「开始吧开始吧」不算纯放行（语气之后不许再出动作）。
    """
    rest = text
    acked = False
    # 应答前缀（可重复、可省略）；后面可以跟语气词（「行啊，开始吧」「OK啦，开始咯」）
    while True:
        taken = _take_ack(rest)
        if taken is None:
            break
        if rest[: len(rest) - len(taken)] not in _GOAHEAD_FILLERS:
            acked = True
        rest = _skip_separators(taken)
        while True:
            taken = _take(rest, _GOAHEAD_TONE)
            if taken is None:
                break
            rest = _skip_separators(taken)
    # 只有应答词与语气词、没有动作词的消息是应答，不注入（「可以的」「好的呀」「好的，收到」）
    if rest == "" and acked:
        return True
    # 主语（可省略）
    taken = _take(rest, _GOAHEAD_SUBJECT)
    if taken is not None:
        rest = _skip_separators(taken)
    # 方式（可重复、可省略）
    while True:
        taken = _take(rest, _GOAHEAD_MANNER)
        if taken is None:
            break
        rest = _skip_separators(taken)
    # 动作（必须有；「开始」后可再接一个动作词）
    taken = _take(rest, _GOAHEAD_ACTION)
    if taken is None:
        return False
    action = rest[: len(rest) - len(taken)]
    rest = _skip_separators(taken)
    if action == "开始":
        taken = _take(rest, tuple(w for w in _GOAHEAD_ACTION if w != "开始"))
        if taken is not None:
            rest = _skip_separators(taken)
    # 语气（可重复、可省略）
    while True:
        taken = _take(rest, _GOAHEAD_TONE)
        if taken is None:
            break
        rest = _skip_separators(taken)
    return rest == ""


def _consume_en_goahead(text: str) -> bool:
    """英文放行：小写、let's 归一成 lets 之后，整条只能由封闭词表组成且含动作词。"""
    words = [w for w in re.split("[ ,，、]+", text.replace("let's", "lets")) if w]
    if not words or len(words) > _GOAHEAD_EN_MAX_WORDS:
        return False
    if set(words) <= _GOAHEAD_EN_ACK_ONLY:
        return True
    if not set(words) <= _GOAHEAD_EN_WORDS:
        return False
    return bool(set(words) & _GOAHEAD_EN_ACTIONS)


def _is_goahead(normalized: str) -> bool:
    """整条恰好是一句纯放行才豁免——放行 = 同意主控已提出的东西并让它开始，
    不带任何新内容（2612041636 起有词表，2612072057 改为按成分消费整条消息：
    自拟 27 句口语放行旧版漏 14 句，背句子背不完；繁体旧版 0 覆盖）。
    硬信号（问号/引号/括号/句内分隔/数字/词表外的字/零宽组合控制字符/超长）
    命中任何一条都不算纯放行；拿不准一律算有意图——宁可多提醒，不漏真指令。"""
    text = normalized.lower()
    if not text:
        return False
    is_cn = any("一" <= c <= "鿿" for c in text)
    if not is_cn:
        text = text.replace("let's", "lets")  # let's 的撇号是词的一部分不是引号，先归一
    if _GOAHEAD_HARD_RE.search(text):
        return False
    if any(unicodedata.category(c) in _GOAHEAD_INVISIBLE_CATEGORIES for c in text):
        return False
    if not is_cn:
        return _consume_en_goahead(text)
    # 中文路径：空白在匹配前去掉
    text = "".join(text.split())
    if not text or len(text) > _GOAHEAD_CN_MAX_CHARS:
        return False
    # 选项前缀（可省略，只许在最前）；后面紧跟字母/数字说明那不是选项（如 ok）就不吃
    match = _GOAHEAD_OPTION_PREFIX_RE.match(text)
    if match and not (match.end() < len(text) and text[match.end()].isalnum()):
        text = _skip_separators(text[match.end():])
    if any(c.isdigit() or "０" <= c <= "９" for c in text):
        return False
    return _consume_cn_goahead(text)


def _has_intent(prompt: str) -> bool:
    """判定「带新意图的消息」：空消息无意图；整条恰好是退出词直接豁免；
    原十个意图词命中仍然算；整条恰好是应答词、选项回答或放行句豁免；
    其余一律按有新意图处理——宁可多提醒，不漏真指令（2612041633/1636/2612072057）。"""
    text = prompt.strip()
    if not text:
        return False
    normalized = _normalize(text)
    if _is_exit_phrase(normalized):
        return False
    if any(k in prompt for k in INTENT_KEYWORDS):
        return True
    if _is_ack(normalized) or _is_option_answer(normalized) or _is_goahead(normalized):
        return False
    return True


def main():
    try:
        data = json.load(sys.stdin)
    except Exception:
        data = {}

    prompt = str(data.get("user_prompt", "") or data.get("prompt", ""))

    # 高危模式加强提醒（保留现有）
    extra = ""
    if any(k in prompt for k in HIGH_RISK_KEYWORDS):
        extra += "\n⚠️ 高危模式（LOOP/全自动/继续）：最易跳过 §0 分流+四象限。本轮务必先查 MEM 再动手。"

    if _has_intent(prompt):
        extra += INTENT_REMINDER

    output = {
        "hookSpecificOutput": {
            "hookEventName": "UserPromptSubmit",
            "additionalContext": NOW_PREFIX + "\n" + REMINDER + extra,
        },
    }
    print(json.dumps(output, ensure_ascii=False))
    sys.exit(0)


if __name__ == "__main__":
    main()
