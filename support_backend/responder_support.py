from __future__ import annotations

from dataclasses import dataclass
import logging
import re
from typing import Awaitable, Callable
from .db import DEFAULT_AUTO_CLOSE_REPLIED_SECONDS
from .filters import EMERGENCY_CONTACT_REPLY

FALLBACK_TEMPLATE_REPLY = (
    "抱歉，当前自动客服暂无法准确确认您的具体情况。我们已为您登记至馆员待办队列，"
    "工作人员将在图书馆公众号后台核实后为您回复。\n"
    "如需加急人工咨询，也可致电：\n"
    "• 咨询台：0754-8650 3247（服务时间：8:15–11:45、14:30–17:00，节假日及寒暑假除外）\n"
    "• 桑浦山校区总服务台：0754-8650 2958\n"
    "• 东海岸校区服务台：0754-8650 2999"
)

UNKNOWN_SCOPE_TEMPLATE_REPLY = (
    "抱歉，我目前仅支持解答汕头大学图书馆相关业务咨询（如开闭馆时间、图书借还续借预约、空间与电子资源使用等）。\n"
    "若您咨询的是馆内业务但暂未被识别，欢迎补充具体问题，或致电人工咨询：\n"
    "• 咨询台：0754-8650 3247（服务时间：8:15–11:45、14:30–17:00，节假日及寒暑假除外）\n"
    "• 桑浦山校区总服务台：0754-8650 2958\n"
    "• 东海岸校区服务台：0754-8650 2999"
)

VAGUE_COMPLAINT_REPLY = (
    "非常抱歉给您带来不好的体验！您目前的描述较简略，暂无法定位具体问题。\n"
    "欢迎补充具体情况（如所在校区/楼层、使用设备或报错现象），"
    "直接以「反馈：……」开头发送即可登记至服务台反馈看板，供馆员核查改进；"
    "如需人工核实处理，也可直接说明具体问题。"
)

_STAFF_CHAT_HANDOFF_REPLY = "这里仅作试问，不会转人工，也不会创建工单。"
_STAFF_CHAT_FEEDBACK_REPLY = "这里仅作试问，不会记录或提交反馈。"
_STAFF_CHAT_EMERGENCY_REPLY = f"{EMERGENCY_CONTACT_REPLY}\n这里仅作试问，未通知馆员或创建工单。"
_STAFF_CHAT_NO_ANSWER = "暂未找到足够的公开资料回答这个问题。可以补充细节再试。这里仅作试问，不会创建工单。"
_STAFF_CHAT_HANDOFF_RE = re.compile(
    r"^(?:请(?:帮我)?|帮我|麻烦(?:帮我)?|我想|我要|能否|能不能|可以)?"
    r"(?:转(?:接)?|找|联系)?人工(?:客服)?(?:吗|吧)?(?::|$)"
)
_STAFF_CHAT_FEEDBACK_RE = re.compile(r"^(?:我想|我要|请帮我)?反馈(?:一下)?(?::|$)")
_STAFF_CHAT_RECEIPT_RE = re.compile(
    r"已(?:经)?(?:(?:为|替|帮)[您你]|(?:将|把)[您你]的(?:意见|反馈|留言))?"
    r"(?:转(?:接|交)?[到给]?人工|(?:登记|记录|提交|创建)(?:了|到|至)?"
    r"(?:[您你]的)?(?:馆员待办|反馈|留言|工单|服务台反馈看板))"
    r"|(?:反馈|留言|工单)已(?:经)?(?:登记|记录|提交|创建)"
)

_VALID_DECISION_ROUTES = frozenset(
    {
        "emergency",
        "public_qa",
        "clarify",
        "staff_action",
        "feedback",
        "greeting",
        "vague_complaint",
        "unknown",
    }
)

DEFAULT_CLARIFY_QUESTION = (
    "为了更准确地解答您的问题，方便补充一下具体情况吗（例如涉及哪个校区、具体业务名称或系统报错提示）？"
)
_DEFAULT_CLARIFY_PROMPT = (
    "读者提出了模糊的图书馆咨询，请用一句简短、礼貌的中文提问引导读者补充关键细节（如校区、业务类型或报错提示），不超过45字，禁止输出链接。"
)

DEFAULT_PRESET_MIN_CONFIDENCE = 0.65
DEFAULT_CASE_RELATION_MIN_CONFIDENCE = 0.5
DEFAULT_ROUTE_DIRECT_MIN_CONFIDENCE = 0.65
DEFAULT_ROUTE_FEEDBACK_MIN_CONFIDENCE = 0.60
DEFAULT_ROUTE_PRESET_MIN_CONFIDENCE = 0.60
DEFAULT_ROUTE_CLARIFY_MIN_CONFIDENCE = 0.40
DEFAULT_ROUTE_EMERGENCY_MIN_CONFIDENCE = 0.35
DEFAULT_REPLIED_CONTINUITY_WINDOW_SECONDS = DEFAULT_AUTO_CLOSE_REPLIED_SECONDS
DEFAULT_CLOSED_REOPEN_WINDOW_SECONDS = 72 * 3600.0

ClarifyGeneratorFn = Callable[[str, str], Awaitable[str] | str]
DeliverReplyFn = Callable[..., Awaitable[int]]

_LOGGER = logging.getLogger("uvicorn.error")
_MAX_CONCURRENT_PRESET_SCANS = 2
_MAX_PENDING_PRESET_SCANS = 32


class WaitForSupplement(Exception):
    """The current message appears unfinished; wait briefly for another message."""


@dataclass(frozen=True, slots=True)
class TriagePlan:
    """Computed routing outcome before post-commit database mutations and outbound send."""

    stage_path: str
    clarified_already: bool
    combined_question: str
    reply_text: str = ""
    trigger_kind: str = "triage_reply"
    decision_route: str = "skipped"
    decision_preset_id: str = ""
    decision_confidence: float | None = None
    decision_duration_ms: int | None = None
    preset_id: str = ""
    source_url: str = ""
    section_title: str = ""
    create_staff_todo: bool = False
    staff_summary: str = ""
    staff_case_kind: str = "staff_todo"
    target_staff_case_id: int | None = None
    append_to_staff_case: bool = False
    close_case_on_ack: bool = False
    record_feedback: bool = False
    allow_closed_case_reopen: bool = True
    decision_error_code: str = ""
    tier2_error_code: str = ""
    learned_rule_id: int | None = None
    route_confidence: float | None = None
    decision_has_active_case: bool = False
    campus_issue: bool = False
    campus: str | None = None
    decision_protocol: str = ""
    source_file_name: str | None = None
    learn_context_ok: bool = False
