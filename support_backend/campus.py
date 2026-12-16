"""Conservative campus extraction for live on-site issues and their replies."""

from __future__ import annotations

from collections.abc import Callable
import re
import unicodedata

_CAMPUS_RE = re.compile(r"桑浦山|东海岸")
_CAMPUS_CODES = {"桑浦山": "sangpushan", "东海岸": "east_coast"}
_CAMPUS_REPLY_RE = re.compile(
    r"^(?:(?:是|在|我在|应该是|更正|改成|不是[^，,。；;]{0,8}[，,。；;]?|"
    r"抱歉|不好意思|刚才说错了|补充(?:一下)?|(?:刚才|之前)?(?:这个问题|温度|空调|暖气)(?:是在|在|是)?)[，,。；;：:\s]*)*"
    r"(?P<campus>桑浦山|东海岸)(?:校区|馆区|图书馆)?"
    r"(?:[，,。；;、\s]*(?:的|在)?(?:第)?[一二三四五六七八九十\d]+(?:楼|层)(?:的)?(?:阅览室|自习室)?)?"
    r"[。！!，,\s]*"
)


def campus_from_text(text: str) -> str | None:
    """Return a campus only when the message names exactly one campus."""
    campuses = set(_CAMPUS_RE.findall(unicodedata.normalize("NFKC", text)))
    return _CAMPUS_CODES[next(iter(campuses))] if len(campuses) == 1 else None


def campus_reply(
    text: str, existing_campus: str | None = None, case_summary: str = "", *,
    allow_explanation: bool = True, explanation_allowed: Callable[[str, str], bool] | None = None,
) -> str | None:
    """Allow additional context after a location when answering a pending campus question."""
    normalized = unicodedata.normalize("NFKC", text).strip()
    match = _CAMPUS_REPLY_RE.match(normalized)
    if not match:
        return None
    if match.end() < len(normalized):
        # Only the pending-ticket path has context. Keep standalone filter matches strict.
        if (
            not allow_explanation or not case_summary or existing_campus or has_explicit_new_topic(normalized)
            or (explanation_allowed is not None and not explanation_allowed(normalized, case_summary))
        ):
            return None
        if campus_from_text(normalized) is None:
            return None
    campus = _CAMPUS_CODES[match.group("campus")]
    if existing_campus and campus != existing_campus and not re.search(
        r"更正|改成|说错|不是|应该是|(?:刚才|之前)?(?:这个问题|温度|空调|暖气)", normalized
    ):
        return None
    return campus


def campus_question(*, pending: bool) -> dict[str, object]:
    """Ask about this message only. Never use a prior ticket as the reader's default location."""
    criteria = {"none": "不符合其他选项，或无法判断。"}
    if pending:
        criteria.update({
            "sangpushan": "正在补充原单的地点，明确指桑浦山校区。",
            "east_coast": "正在补充原单的地点，明确指东海岸校区。",
            "partial": "明确在补充原单地点，但仅提供楼层、房间等，无法确定校区。",
        })
    criteria.update({
        "onsite_unknown": "反映馆内正在发生、需要现场处置的新问题，未说明校区或校区不明。",
        "onsite_sangpushan": "反映桑浦山校区馆内正在发生、需要现场处置的新问题。",
        "onsite_east_coast": "反映东海岸校区馆内正在发生、需要现场处置的新问题。",
        "desk_sangpushan": "仅询问桑浦山校区服务台的联系方式。",
        "desk_east_coast": "仅询问东海岸校区服务台的联系方式。",
        "common": "业务明确、两校区通用的公开咨询，无需提供校区即可回答。",
    })
    return {
        "type": "choice",
        "instructions": (
            "只判断最新留言。结合 state.base_context 理解校区简称、口语和明显同音错字；不确定不要猜。"
            "等待读者补充校区时，地点后附情况、致谢或无需处理仍是对原单的补充，优先判断地点。"
            "换题或另问业务不算补充，不继承历史校区。"
            "馆内冷热不适、噪音、设施故障等即使只口语描述现状，也需要现场处置。"
            "历史叙述、改进建议、咨询流程、个人账户核查不算现场问题。"
        ),
        "criteria": criteria,
    }


def explicit_new_topic(text: str) -> str:
    """Return a separate topic after a campus answer, without carrying its campus forward."""
    if not _CAMPUS_RE.search(text):
        return ""
    marker = re.search(r"(?:另外|另一个问题|换个话题|顺便问|再问|还有(?:个|一个)问题)", text)
    return text[marker.end():].lstrip("，,。；;：:？? \t") if marker else ""


def has_explicit_new_topic(text: str) -> bool:
    return bool(explicit_new_topic(text))
