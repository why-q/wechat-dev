"""Static data and helpers for templates."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import re

@dataclass(frozen=True, slots=True)
class SystemTemplateSpec:
    """Canonical specification for one required system fixed-reply template."""

    template_id: str
    title: str
    slot: str
    description: str
    default_body: str

SYSTEM_TEMPLATE_SPECS: tuple[SystemTemplateSpec, ...] = (
    SystemTemplateSpec(
        template_id="greeting",
        title="读者问候",
        slot="greeting",
        description="读者发送孤立问候词或决策模型判定问候时的直返欢迎语",
        default_body=(
            "您好！这里是汕头大学图书馆智能客服，请问有什么可以帮您？"
            "（支持咨询开闭馆时间、图书借还续借预约、电子资源及馆内服务等）"
        ),
    ),
    SystemTemplateSpec(
        template_id="vague_complaint",
        title="模糊抱怨引导",
        slot="vague_complaint",
        description="读者表达笼统不满但缺少具体信息时的引导回复",
        default_body=(
            "非常抱歉给您带来不好的体验！您目前的描述较简略，暂无法定位具体问题。\n"
            "欢迎补充具体情况（如所在校区/楼层、使用设备或报错现象），"
            "直接以「反馈：……」开头发送即可登记至服务台反馈看板，供馆员核查改进；"
            "如需人工核实处理，也可直接说明具体问题。"
        ),
    ),
    SystemTemplateSpec(
        template_id="unknown",
        title="超出服务范围",
        slot="unknown",
        description="问题超出图书馆服务范围时的引导与联系方式回复",
        default_body=(
            "抱歉，我目前仅支持解答汕头大学图书馆相关业务咨询（如开闭馆时间、图书借还续借预约、空间与电子资源使用等）。\n"
            "若您咨询的是馆内业务但暂未被识别，欢迎补充具体问题，或致电人工咨询：\n"
            "• 咨询台：0754-8650 3247（服务时间：8:15–11:45、14:30–17:00，节假日及寒暑假除外）\n"
            "• 桑浦山校区总服务台：0754-8650 2958\n"
            "• 东海岸校区服务台：0754-8650 2999"
        ),
    ),
    SystemTemplateSpec(
        template_id="emergency",
        title="紧急情况值班热线",
        slot="emergency",
        description="命中安全/医疗/人身被困紧急规则或路由时的立即回复热线",
        default_body=(
            "如您遇到紧急情况，请立即联系图书馆值班工作人员：\n"
            "• 桑浦山校区服务台：0754-8650 2958（校园网短号 882958）\n"
            "• 东海岸校区服务台：0754-8650 2999（校园网短号 882999）\n"
            "• 咨询台：0754-8650 3247（校园网短号 883247）\n"
            "• 图书馆办公室：0754-8650 2021（校园网短号 882021）\n"
            "若遇人身安全、医疗或火警等突发情况且服务台暂未接通或处于非开馆时段，"
            "请立即联系学校保卫处或拨打 110 / 119 / 120。"
        ),
    ),
    SystemTemplateSpec(
        template_id="feedback",
        title="意见反馈回执",
        slot="feedback",
        description="读者发送意见建议或表扬并登记反馈看板后的回执",
        default_body=(
            "感谢您的意见与反馈！我们已将您的留言记录到服务台反馈看板，供馆员跟进与改进参考。"
            "如需咨询具体馆藏或借阅问题，欢迎随时继续发送文字消息。"
        ),
    ),
    SystemTemplateSpec(
        template_id="fallback",
        title="人工兜底提示",
        slot="fallback",
        description="转人工待办或模型不可用时发给读者的兜底提示",
        default_body=(
            "抱歉，当前自动客服暂无法准确确认您的具体情况。我们已为您登记至馆员待办队列，"
            "工作人员将在图书馆公众号后台核实后为您回复。\n"
            "如需加急人工咨询，也可致电：\n"
            "• 咨询台：0754-8650 3247（服务时间：8:15–11:45、14:30–17:00，节假日及寒暑假除外）\n"
            "• 桑浦山校区总服务台：0754-8650 2958\n"
            "• 东海岸校区服务台：0754-8650 2999"
        ),
    ),
    SystemTemplateSpec(
        template_id="default_clarify",
        title="默认追问话术",
        slot="default_clarify",
        description="需要澄清但模型未生成有效追问句时的默认澄清问题",
        default_body=(
            "为了更准确地解答您的问题，方便补充一下具体情况吗（例如涉及哪个校区、具体业务名称或系统报错提示）？"
        ),
    ),
    SystemTemplateSpec(
        template_id="gray_enroll_added",
        title="灰度入组成功回执",
        slot="gray_enroll_added",
        description="读者首次发送灰度口令加入自动回复白名单时的回执",
        default_body=(
            "已将您加入图书馆 AI 客服自动回复灰度测试白名单！接下来您可以直接发送图书馆相关问题进行测试。"
        ),
    ),
    SystemTemplateSpec(
        template_id="gray_enroll_removed",
        title="退出灰度名单回执",
        slot="gray_enroll_removed",
        description="读者再次发送灰度口令退出自动回复白名单时的回执",
        default_body=(
            "您已退出图书馆 AI 客服自动回复测试白名单。再次发送相同口令即可重新加入。"
        ),
    ),
    SystemTemplateSpec(
        template_id="ai_disclosure",
        title="AI 答复提示",
        slot="ai_disclosure",
        description="附在 AI 答复末尾的提示，不用于固定回复",
        default_body="—— 以上答复由 AI 生成，仅供参考。如有错误或不合逻辑，请发送「反馈：具体问题」，将登记为读者反馈。需人工协助，请发送「人工」。",
    ),
)

SYSTEM_TEMPLATE_MAP: dict[str, SystemTemplateSpec] = {
    spec.template_id: spec for spec in SYSTEM_TEMPLATE_SPECS
}

REQUIRED_SYSTEM_TEMPLATE_IDS: frozenset[str] = frozenset(SYSTEM_TEMPLATE_MAP.keys())

MAX_TEMPLATE_BODY_BYTES = 1800

MAX_AI_DISCLOSURE_BODY_BYTES = 600

MAX_TEMPLATE_FILE_BYTES = 64 * 1024

def template_body_byte_limit(template_id: str) -> int:
    return MAX_AI_DISCLOSURE_BODY_BYTES if template_id == "ai_disclosure" else MAX_TEMPLATE_BODY_BYTES

_TEMPLATE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,47}$")

_DANGEROUS_HTML_TAG_RE = re.compile(
    r"<\s*/?\s*(?:script|iframe|style|object|embed)(?:[\s/>]|$)",
    re.IGNORECASE,
)

@dataclass(frozen=True, slots=True)
class TemplateDocument:
    """A single fixed-reply template loaded from Markdown or system default fallback."""

    template_id: str
    title: str
    slot: str
    required: bool
    enabled: bool
    body: str
    description: str
    source_path: Path | None
    is_custom: bool
    is_modified_from_default: bool
    raw_markdown: str

@dataclass(frozen=True, slots=True)
class TemplateLoadError:
    """Isolated load/validation error for a single template file on disk."""

    filename: str
    error: str

@dataclass(frozen=True, slots=True)
class TemplateMarkdownValidation:
    """Structured validation outcome for a fixed-reply template Markdown payload."""

    ok: bool
    template_id: str
    title: str
    slot: str
    required: bool
    enabled: bool
    body: str
    description: str
    errors: tuple[str, ...]
    warnings: tuple[str, ...]
    body_utf8_bytes: int
