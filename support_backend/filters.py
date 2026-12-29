"""Filter rules, preset contact/feedback templates, and unresolved staff case matching."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
import re
from typing import Any
import unicodedata

from .campus import campus_reply, has_explicit_new_topic

EMERGENCY_CONTACT_REPLY = (
    "如您遇到紧急情况，请立即联系图书馆值班工作人员：\n"
    "• 桑浦山校区服务台：0754-8650 2958（校园网短号 882958）\n"
    "• 东海岸校区服务台：0754-8650 2999（校园网短号 882999）\n"
    "• 咨询台：0754-8650 3247（校园网短号 883247）\n"
    "• 图书馆办公室：0754-8650 2021（校园网短号 882021）\n"
    "若遇人身安全、医疗或火警等突发情况且服务台暂未接通或处于非开馆时段，"
    "请立即联系学校保卫处或拨打 110 / 119 / 120。"
)

FEEDBACK_RECEIVED_REPLY = (
    "感谢您的意见与反馈！我们已将您的留言记录到服务台反馈看板，供馆员跟进与改进参考。"
    "如需咨询具体馆藏或借阅问题，欢迎随时继续发送文字消息。"
)

GREETING_REPLY = (
    "您好！这里是汕头大学图书馆智能客服，请问有什么可以帮您？"
    "（支持咨询开闭馆时间、图书借还续借预约、电子资源及馆内服务等）"
)

HUMAN_HANDOFF_REPLY = "已为您登记馆员待办，本条请求不经过 AI 分诊。馆员会通过图书馆公众号跟进；需要补充时请继续发送消息。"
_EXPLICIT_HUMAN_REQUEST_TOKENS = frozenset({"人工", "转人工", "人工客服", "转人工客服"})

DEFAULT_GRAY_ENROLL_KEYWORD = ""

GRAY_ENROLL_ADDED_REPLY = (
    "已将您加入图书馆 AI 客服自动回复灰度测试白名单！接下来您可以直接发送图书馆相关问题进行测试。"
)

GRAY_ENROLL_REMOVED_REPLY = (
    "您已退出图书馆 AI 客服自动回复测试白名单。再次发送相同口令即可重新加入。"
)

_URL_ONLY_RE = re.compile(
    r"^(?:https?://\S+|www\.\S+)(?:\s+(?:https?://\S+|www\.\S+))*$",
    re.IGNORECASE,
)
_WECHAT_EMOJI_RE = re.compile(r"(?:\[[^\]]{1,12}\]|/::?[A-Za-z)!$]{1,4})")
_WECHAT_UNSUPPORTED_PLACEHOLDER_RE = re.compile(
    r"^(?:[\[【]\s*"
    r"(?:"
    r"收到不支持的消息类型[，,\s]*暂无法显示[。.!]?"
    r"|暂不支持的消息类型[，,\s]*暂无法显示[。.!]?"
    r"|unsupported\s+message(?:\s+type)?\.?"
    r"|received\s+an?\s+unsupported\s+message(?:\s+type)?\.?"
    r")"
    r"\s*[\]】])$",
    re.IGNORECASE,
)
_EMOJI_MODIFIER_CODEPOINTS = frozenset({"\u200d", "\ufe0e", "\ufe0f", "\u20e3"})

_GREETING_EXACT_TOKENS = frozenset(
    {
        "你好",
        "您好",
        "你好呀",
        "你好啊",
        "在吗",
        "在不在",
        "有人吗",
        "有人在吗",
        "在么",
        "hi",
        "hello",
        "hey",
        "哈喽",
    }
)

_INVALID_EXACT_TOKENS = frozenset(
    {
        "test",
        "testing",
        "测试",
        "收到",
        "谢谢",
        "多谢",
        "感谢",
        "ok",
        "好的",
        "好吧",
        "嗯",
        "嗯嗯",
        "哦",
        "哦哦",
        "1",
        "0",
    }
)

# Minimal, high-precision offline hard emergency rules.
# Ambiguous or nuanced physical/safety incidents are handled by Tier 1b Decision Model (`route="emergency"`).
_HARD_EMERGENCY_RE = re.compile(
    r"(?:救命|快来人|快打\s*1(?:10|19|20)|需要\s*1(?:10|19|20)|"
    r"(?<!门禁)(?<!防盗门)(?<!闸机)(?<!安全门)报警|打\s*1(?:19|20)|叫救护车|"
    r"(?:着火|起火|失火|冒烟|浓烟|爆管|大量漏水|漏电|触电)(?:了|！|!)?|"
    r"(?:楼|馆|室|区|厕所|洗手间|卫生间|现场|这里).{0,6}(?:着火|起火|失火|火灾|冒烟|浓烟|爆管|大量漏水|漏电|触电)|"
    r"(?:有人|同学|读者|朋友|这边|现场).{0,6}(?:晕倒|昏倒|昏迷|休克|抽搐|大出血|流血|受伤|摔伤|打架|斗殴|持刀|袭击|骚扰|偷拍|猝死|心脏病|呼吸困难)|"
    r"我(?:现在|突然|刚才|快|要|这边|在.{0,3})?(?:晕倒|昏倒|昏迷|休克|抽搐|大出血|流血|受伤|摔伤|呼吸困难|心脏病)|"
    r"突发(?:心脏病|疾病|晕倒|昏迷))"
)
_HARD_EMERGENCY_BOOK_LOOKUP_RE = re.compile(
    r"(?:(?:书|书籍|文献|论文|教材|知识|科普|预防|手册|目录|借|查).{0,8}(?:火灾|消防|急救|触电|漏电|晕倒)|"
    r"(?:火灾|消防|急救|逃生|触电|漏电).{0,6}(?:的书|书籍|知识|科普|预防|防护|演练|讲座|手册|箱)|"
    r"《[^》]{1,30}》)"
)
_HARD_EMERGENCY_LIVE_OVERRIDE_RE = re.compile(
    r"(?:救命|快来人|快打\s*1(?:10|19|20)|需要\s*1(?:10|19|20)|打\s*1(?:19|20)|叫救护车|"
    r"(?:有人|同学|读者|朋友|这边|现场).{0,6}(?:晕倒|昏倒|昏迷|休克|抽搐|大出血|流血|受伤|摔伤|打架|斗殴|持刀|袭击|骚扰|偷拍|猝死|心脏病|呼吸困难)|"
    r"突发(?:心脏病|疾病|晕倒|昏迷)|"
    r"(?:[一二三四五六七八九十0-9]楼|图书馆|馆内|馆里|阅览室|自习室|期刊室|研讨室|洗手间|卫生间|厕所|电梯|楼梯|图书区|阅览区|现场|这里)"
    r"[^关于有关？?《》]{0,6}(?:着火|起火|失火|冒烟|浓烟|爆管|大量漏水|漏电|触电))"
)

_EXPLICIT_HUMAN_TRAPPED_RE = re.compile(
    r"(?:(?:我|人|同学|我们)(?:被?反锁|被锁|被困|被关|困在|关在|出不去|出不来)|"
    r"(?:我|人|同学|我们)(?:现在|刚才|还|被)?(?:被?锁在|反锁在|困在|关在)(?:图书馆|馆里|馆内|自习室|研讨室|洗手间|卫生间|厕所|电梯|楼梯|楼里|里面))"
)
_HARD_PHYSICAL_TRAPPED_RE = re.compile(
    r"(?:锁在图书馆|"
    r"(?:被锁在|反锁在).{0,10}(?:图书馆|里面|馆里|馆内|自习室|研讨室|洗手间|卫生间|厕所|电梯|楼梯|楼里)|"
    r"(?:被困在|困在|关在)(?:图书馆|馆里|馆内|电梯|自习室|研讨室|洗手间|卫生间|厕所|楼梯|楼里|里面)|"
    r"(?:打不开门|门(?:反锁|打不开|锁住|锁死)).{0,12}(?:出不去|出不来)|"
    r"(?:出不去|出不来).{0,12}(?:打不开门|门(?:反锁|打不开|锁住|锁死)|被锁|反锁|闭馆|图书馆|电梯|自习室|卫生间|洗手间|厕所)|"
    r"闭馆.{0,12}(?:还在馆|出不去|出不来|被锁|反锁)|"
    r"(?:图书馆|馆里|馆内|自习室|研讨室|洗手间|卫生间|厕所|电梯).{0,10}(?:出不去|出不来))"
)
_NON_HUMAN_LOCK_SUBJECT_RE = re.compile(
    r"(?:书包|包包|包|东西|物品|图书(?!馆)|书本|电脑|手机|雨伞|水杯|耳机|钥匙|校园卡|借阅卡|借书证|读者证|一卡通|门禁卡|账号|账户|密码).{0,8}(?:还)?(?:被|反)?锁"
)
_LOCKER_OR_MACHINE_CONTEXT_RE = re.compile(
    r"(?:储物柜|存包柜|寄包柜|寄存柜|电子柜|柜子|借还机)"
)

_PURCHASE_RECOMMENDATION_RE = re.compile(r"(?:荐购|推荐购买|推荐买|增订期刊|购买新书)")
_ACTIVE_INCIDENT_OR_QUESTION_RE = re.compile(
    r"(?:怎么|如何|请问|为什么|为何|在哪|几点|什么时候|能否|能不能|可不可以|可以吗|吗[？?]?$|"
    r"[？?]$|(?P<incident>投诉|举报|占位|占座|吵死|扣费|扣钱|罚[款钱]|报错|打不开|扫不了|退钱|丢失|遗失))"
)
_FEEDBACK_POSITIVE_OR_SUGGESTION_RE = re.compile(
    r"(?:^(?:建议|反馈|意见|意见建议|提议|吐槽|表扬|点赞)[:：\s]*|"
    r"提个?建议|提个?意见|反映一下|反馈一下|给你们提|提一点建议|提点意见|"
    r"表扬(?:一下)?(?:图书馆|工作人员|馆员|阿姨)|建议(?:图书馆|贵馆|你们|二楼|三楼|东海岸|桑浦山)?(?:增加|增设|多加|多放|改进|调整|优化|改善|取消|开通|配备))"
)

_AI_RESPONSE_REPORT_RE = re.compile(r"^反馈[：:]\s*\S")

_STRONG_FOLLOW_UP_MARKERS = (
    "还是不行",
    "依然不行",
    "依旧不行",
    "试过了",
    "没用",
    "解决不了",
    "还是报错",
    "还是失败",
    "还是没收到",
    "还没收到",
    "还没好",
    "刚才",
    "刚刚",
    "补充一下",
    "补充说明",
    "我的是",
    "学号",
    "卡号",
    "姓名",
    "手机号",
    "截图",
    "还是那样",
    "现在还是",
    "那这个",
)
_GENERIC_FOLLOW_UP_OPENERS = (
    "还有",
    "那请问",
    "请问一下",
    "另外",
)
_FOLLOW_UP_MARKERS = _STRONG_FOLLOW_UP_MARKERS + _GENERIC_FOLLOW_UP_OPENERS
_DISTINCT_NEW_TOPIC_RE = re.compile(
    r"(?:几点(?:开馆|关门|闭馆|开门)|开馆时间|闭馆时间|饮水机在哪里|WiFi|校园网|怎么借书|图书怎么预约|怎么荐购|推荐购买)",
    re.IGNORECASE,
)
_BIGRAM_DOMAIN_STOPWORDS = (
    "图书馆",
    "东海岸",
    "桑浦山",
    "请问",
    "老师",
    "一下",
    "什么",
    "怎么",
    "可以",
    "哪里",
)
_BIGRAM_STOPWORD_RE = re.compile(
    "|".join(re.escape(word) for word in sorted(_BIGRAM_DOMAIN_STOPWORDS, key=len, reverse=True))
)
_READER_ACK_CLOSE_RE = re.compile(
    r"^(?:(?:好的?|好滴|好哒|嗯嗯?|哦哦?|ok|okay|收到|明白(?:了)?|懂了|知道了|了解(?:了)?|没问题(?:了)?|可以了|解决(?:了|啦)|不用了|谢谢(?:您|你|老师|馆员|啦|呀)?|多谢(?:啦)?|感谢(?:您|你|老师)?|非常感谢|太感谢(?:您|你|了)?|thanks|thank\s*you|thx)[，,。.！!~～\s]*){1,3}$",
    re.IGNORECASE,
)


def is_reader_closing_ack(text: str, *, rule_catalog: Any = None) -> bool:
    """Return True when a short message is a pure gratitude/acknowledgment with no follow-up question."""
    normalized = _normalize_for_match(_WECHAT_EMOJI_RE.sub("", text or ""))
    if not normalized:
        return False
    if rule_catalog is not None:
        return bool(rule_catalog.match_closing_ack(normalized))
    if len(normalized) > 24:
        return False
    if "?" in normalized or "？" in normalized:
        return False
    return _READER_ACK_CLOSE_RE.match(normalized) is not None


@dataclass(frozen=True, slots=True)
class FilterDecision:
    """Outcome of classifying one inbound WeChat message or event."""

    category: str  # emergency | feedback | greeting | gray_enroll | human_request | unsupported | question | invalid
    reason: str
    normalized_text: str


def _normalize_for_match(text: str) -> str:
    return " ".join(unicodedata.normalize("NFKC", text).split()).strip()


def is_wechat_unsupported_placeholder(text: str, *, rule_catalog: Any = None) -> bool:
    """Return True when text is WeChat's server-generated placeholder for stickers/unsupported rich media."""
    normalized = _normalize_for_match(text or "")
    if not normalized:
        return False
    if rule_catalog is not None:
        matched, _ = rule_catalog.match_wechat_placeholder(normalized)
        return bool(matched)
    return _WECHAT_UNSUPPORTED_PLACEHOLDER_RE.match(normalized) is not None


def _strip_edge_punctuation(text: str) -> str:
    chars: list[str] = []
    for ch in text:
        if ch in _EMOJI_MODIFIER_CODEPOINTS:
            continue
        cat = unicodedata.category(ch)
        if cat.startswith(("P", "S", "C", "Z")):
            continue
        chars.append(ch)
    return "".join(chars)


def _normalize_keyword(text: str) -> str:
    """Normalize a short command keyword while keeping internal word boundaries intact."""
    normalized = _normalize_for_match(text)
    start = 0
    end = len(normalized)
    while start < end and unicodedata.category(normalized[start]).startswith(("P", "S", "C", "Z")):
        start += 1
    while end > start and unicodedata.category(normalized[end - 1]).startswith(("P", "S", "C", "Z")):
        end -= 1
    return " ".join(normalized[start:end].split()).casefold()


def _extract_cjk_bigrams(
    text: str,
    *,
    stopword_re: re.Pattern[str] | None = _BIGRAM_STOPWORD_RE,
) -> set[str]:
    cleaned = stopword_re.sub(" ", text.lower()) if stopword_re is not None else text.lower()
    bigrams: set[str] = set()
    for segment in re.findall(r"[\u4e00-\u9fffA-Za-z0-9]+", cleaned):
        if len(segment) >= 2:
            for idx in range(len(segment) - 1):
                bigrams.add(segment[idx : idx + 2])
    return bigrams


def _is_hard_safety_or_medical_emergency(normalized_text: str) -> bool:
    if not _HARD_EMERGENCY_RE.search(normalized_text):
        return False
    if _HARD_EMERGENCY_LIVE_OVERRIDE_RE.search(normalized_text):
        return True
    return not _HARD_EMERGENCY_BOOK_LOOKUP_RE.search(normalized_text)


def _is_hard_physical_trapped_emergency(normalized_text: str) -> bool:
    if _EXPLICIT_HUMAN_TRAPPED_RE.search(normalized_text):
        return True
    if not _HARD_PHYSICAL_TRAPPED_RE.search(normalized_text):
        return False
    if _NON_HUMAN_LOCK_SUBJECT_RE.search(normalized_text):
        return False
    if _LOCKER_OR_MACHINE_CONTEXT_RE.search(normalized_text):
        return False
    return True


def classify_message(
    msg_type: str,
    content: str = "",
    event: str = "",
    *,
    gray_enroll_keyword: str = DEFAULT_GRAY_ENROLL_KEYWORD,
    extra_greeting_tokens: frozenset[str] = frozenset(),
    extra_invalid_tokens: frozenset[str] = frozenset(),
    rule_catalog: Any = None,
) -> FilterDecision:
    """Classify an inbound callback payload into Filter branches."""
    normalized_type = msg_type.strip().lower()
    normalized_event = event.strip()
    if normalized_type != "text":
        reason = f"wechat_event:{normalized_event or 'unknown'}" if normalized_type == "event" else f"media:{normalized_type or 'unknown'}"
        return FilterDecision(category="unsupported", reason=reason, normalized_text="")

    trimmed_text = " ".join(content.split())
    normalized_text = _normalize_for_match(content)
    if not normalized_text:
        return FilterDecision(category="invalid", reason="empty_text", normalized_text="")

    if _URL_ONLY_RE.match(normalized_text):
        return FilterDecision(category="unsupported", reason="text_only_url", normalized_text=trimmed_text)

    if rule_catalog is not None:
        matched_placeholder, placeholder_reason = rule_catalog.match_wechat_placeholder(normalized_text)
        if matched_placeholder:
            return FilterDecision(
                category="invalid",
                reason=placeholder_reason or "wechat_unsupported_placeholder",
                normalized_text=trimmed_text,
            )
    elif _WECHAT_UNSUPPORTED_PLACEHOLDER_RE.match(normalized_text):
        return FilterDecision(
            category="invalid",
            reason="wechat_unsupported_placeholder",
            normalized_text=trimmed_text,
        )

    without_emoji = _normalize_for_match(_WECHAT_EMOJI_RE.sub("", normalized_text))
    if not without_emoji:
        return FilterDecision(category="invalid", reason="emoji_only", normalized_text=trimmed_text)

    core_token = _strip_edge_punctuation(without_emoji).lower()
    if not core_token:
        return FilterDecision(category="invalid", reason="punctuation_only", normalized_text=trimmed_text)

    enroll_target = _normalize_keyword(gray_enroll_keyword)
    normalized_phrase = _normalize_keyword(without_emoji)
    if normalized_phrase.replace(" ", "") in _EXPLICIT_HUMAN_REQUEST_TOKENS:
        return FilterDecision(
            category="human_request",
            reason="explicit_human_request",
            normalized_text=trimmed_text,
        )

    if campus_reply(normalized_text) is not None:
        return FilterDecision(category="question", reason="campus_reply", normalized_text=trimmed_text)

    if enroll_target and normalized_phrase == enroll_target:
        return FilterDecision(category="gray_enroll", reason="gray_allowlist_keyword", normalized_text=trimmed_text)

    if rule_catalog is not None:
        matched_greeting, greeting_reason = rule_catalog.match_greeting(
            core_token,
            normalized_phrase,
            normalized_text,
        )
        if matched_greeting:
            return FilterDecision(
                category="greeting",
                reason=greeting_reason or "reader_greeting",
                normalized_text=trimmed_text,
            )
    elif core_token in _GREETING_EXACT_TOKENS:
        return FilterDecision(category="greeting", reason="reader_greeting", normalized_text=trimmed_text)

    if extra_greeting_tokens and (
        core_token in extra_greeting_tokens or normalized_phrase in extra_greeting_tokens
    ):
        return FilterDecision(category="greeting", reason="learned_greeting", normalized_text=trimmed_text)

    if rule_catalog is not None:
        matched_invalid, invalid_reason = rule_catalog.match_invalid(
            core_token,
            normalized_phrase,
            normalized_text,
        )
        if matched_invalid:
            return FilterDecision(
                category="invalid",
                reason=invalid_reason or "noise_or_greeting",
                normalized_text=trimmed_text,
            )
        if rule_catalog.match_closing_ack(without_emoji):
            return FilterDecision(
                category="invalid",
                reason="noise_or_greeting",
                normalized_text=trimmed_text,
            )
    elif core_token in _INVALID_EXACT_TOKENS or is_reader_closing_ack(without_emoji):
        return FilterDecision(category="invalid", reason="noise_or_greeting", normalized_text=trimmed_text)

    if extra_invalid_tokens and (
        core_token in extra_invalid_tokens or normalized_phrase in extra_invalid_tokens
    ):
        return FilterDecision(category="invalid", reason="learned_invalid", normalized_text=trimmed_text)

    if rule_catalog is not None:
        matched_emergency, emergency_reason = rule_catalog.match_emergency(normalized_text)
        if matched_emergency:
            return FilterDecision(
                category="emergency",
                reason=emergency_reason or "emergency_rule",
                normalized_text=trimmed_text,
            )

    else:
        if _is_hard_safety_or_medical_emergency(normalized_text):
            return FilterDecision(category="emergency", reason="safety_or_medical_keyword", normalized_text=trimmed_text)
        if _is_hard_physical_trapped_emergency(normalized_text):
            return FilterDecision(category="emergency", reason="physical_trapped", normalized_text=trimmed_text)

    if _AI_RESPONSE_REPORT_RE.match(normalized_text):
        incident = _ACTIVE_INCIDENT_OR_QUESTION_RE.search(normalized_text)
        if incident and incident.group("incident"):
            return FilterDecision(category="question", reason="normal_text_question", normalized_text=trimmed_text)
        return FilterDecision(category="feedback", reason="reader_suggestion", normalized_text=trimmed_text)

    if rule_catalog is not None:
        matched_feedback, feedback_reason = rule_catalog.match_feedback(normalized_text)
        if matched_feedback:
            return FilterDecision(
                category="feedback",
                reason=feedback_reason or "reader_suggestion",
                normalized_text=trimmed_text,
            )
    else:
        if (
            _FEEDBACK_POSITIVE_OR_SUGGESTION_RE.search(normalized_text)
            and not _PURCHASE_RECOMMENDATION_RE.search(normalized_text)
            and not _ACTIVE_INCIDENT_OR_QUESTION_RE.search(normalized_text)
        ):
            return FilterDecision(category="feedback", reason="reader_suggestion", normalized_text=trimmed_text)

    return FilterDecision(category="question", reason="normal_text_question", normalized_text=trimmed_text)


def default_same_case_matcher(
    merged_text: str,
    open_case: dict[str, Any],
    *,
    now_epoch: float,
    continuation_window_seconds: float = 1800.0,
    rule_catalog: Any = None,
) -> tuple[bool, str]:
    """Conservative rule fallback: only explicit follow-up markers or clear keyword overlap."""
    normalized = _normalize_for_match(merged_text)
    if not normalized:
        return False, "empty_text"

    if has_explicit_new_topic(normalized) and open_case.get("needs_campus"):
        return False, "distinct_new_topic"

    case_ts_raw = open_case.get("updated_at_epoch")
    if case_ts_raw is None:
        case_ts_raw = open_case.get("created_at_epoch")
    if (
        continuation_window_seconds > 0
        and isinstance(now_epoch, (int, float))
        and not isinstance(now_epoch, bool)
        and isinstance(case_ts_raw, (int, float))
        and not isinstance(case_ts_raw, bool)
        and (float(now_epoch) - float(case_ts_raw) > float(continuation_window_seconds))
    ):
        return False, "continuation_window_expired"

    if rule_catalog is not None:
        cfg = rule_catalog.same_case_config()
        strong_markers = cfg.strong_markers
        generic_openers = cfg.generic_openers
        new_topic_regexes = cfg.new_topic_regexes
        stopword_re = cfg.bigram_stopword_re
    else:
        strong_markers = _STRONG_FOLLOW_UP_MARKERS
        generic_openers = _GENERIC_FOLLOW_UP_OPENERS
        new_topic_regexes = (_DISTINCT_NEW_TOPIC_RE,)
        stopword_re = _BIGRAM_STOPWORD_RE

    if any(marker in normalized for marker in strong_markers):
        return True, "follow_up_marker"

    if any(rx.search(normalized) for rx in new_topic_regexes):
        return False, "distinct_new_topic"

    if any(opener in normalized for opener in generic_openers):
        return True, "follow_up_marker"

    terms = _extract_cjk_bigrams(normalized, stopword_re=stopword_re)
    if _case_topic_overlap(terms, open_case, stopword_re) >= 2:
        return True, "topic_overlap"
    return False, "distinct_new_topic"


# Question wording can distinguish phrasing, not which ongoing business the reader means.
_CASE_QUESTION_WORDS_RE = re.compile(r"我想|咨询|请教|问题|需要|如何|怎样|操作|办理|方法|步骤|流程|方式")


def case_topic_scorer(
    merged_text: str, *, rule_catalog: Any = None, current_summary: str = "",
) -> Callable[[dict[str, Any]], int] | None:
    """Rank competing tickets by topic when the current one shares the reader's subject."""
    normalized = _normalize_for_match(merged_text)
    cfg = rule_catalog.same_case_config() if rule_catalog is not None else None
    new_topic_regexes = cfg.new_topic_regexes if cfg is not None else (_DISTINCT_NEW_TOPIC_RE,)
    if any(rx.search(normalized) for rx in new_topic_regexes):
        return None
    stopword_re = cfg.bigram_stopword_re if cfg is not None else _BIGRAM_STOPWORD_RE
    subject = _CASE_QUESTION_WORDS_RE.sub(" ", normalized) if current_summary else normalized
    terms = _extract_cjk_bigrams(subject, stopword_re=stopword_re)
    if subject != normalized and terms.isdisjoint(_extract_cjk_bigrams(current_summary, stopword_re=stopword_re)):
        # A different subject still gets the original full-text ranking.
        terms = _extract_cjk_bigrams(normalized, stopword_re=stopword_re)
    if len(terms) < 2:
        return None
    new_campus_topic = has_explicit_new_topic(normalized)

    def score(case: dict[str, Any]) -> int:
        if new_campus_topic and case.get("needs_campus"):
            return 0
        return _case_topic_overlap(terms, case, stopword_re)

    return score


def _case_topic_overlap(
    terms: set[str], open_case: dict[str, Any], stopword_re: re.Pattern[str] | None,
) -> int:
    case_context = " ".join(
        part
        for part in (
            str(open_case.get("summary") or ""),
            str(open_case.get("latest_message") or ""),
            str(open_case.get("recent_messages_text") or ""),
        )
        if part
    )
    return sum(term in terms for term in _extract_cjk_bigrams(case_context, stopword_re=stopword_re))
