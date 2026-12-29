"""Static data and helpers for preset workflow."""

from __future__ import annotations

from collections.abc import Sequence
import re
from typing import Any
from .presets import PresetCatalog, normalize_alias_text

_PRESET_ID_RE = re.compile(r"^[a-zA-Z0-9_-]{3,64}$")

_URL_RE = re.compile(r"https?://[A-Za-z0-9._~:/?#\[\]!$&'+;=%-]+", re.IGNORECASE)

_LIB_PHONE_AREA_RE = re.compile(r"(?<!\d)0754[- \t]*\d{4}[- \t]*\d{4}(?!\d)")

_LIB_PHONE_LOCAL_RE = re.compile(r"(?<!\d)8650[- \t]?\d{4}(?!\d)")

_MOBILE_PHONE_RE = re.compile(r"(?<!\d)1[3-9]\d(?:[- \t]?\d{4}){2}(?!\d)")

_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")

_OFFICIAL_LIBRARY_EMAILS = frozenset(
    {
        "o_refslib@stu.edu.cn",
        "o_lib@stu.edu.cn",
        "lib@stu.edu.cn",
        "library@stu.edu.cn",
        "refslib@stu.edu.cn",
        "stunic@stu.edu.cn",
    }
)

_LONG_DIGITS_RE = re.compile(r"(?<!\d)\d{8,18}(?!\d)")

_ONE_OFF_PHRASES: tuple[str, ...] = (
    "已帮您",
    "已为您",
    "刚为您",
    "刚才帮您",
    "您的学号",
    "您的借阅证号",
    "已手动为您",
    "已帮同学",
    "特例为您",
)

def _is_official_library_email(email: str) -> bool:
    lower = email.strip().lower()
    if lower in _OFFICIAL_LIBRARY_EMAILS:
        return True
    local, _, domain = lower.partition("@")
    if domain == "lib.stu.edu.cn":
        return True
    if domain == "stu.edu.cn" and local.startswith("o_"):
        return True
    return False

def _strip_allowed_public_tokens(text: str, *, policy_catalog: Any = None) -> str:
    if policy_catalog is not None:
        return policy_catalog.preset_and_redaction_guardrails.strip_allowed_public_tokens(text)
    cleaned = _URL_RE.sub(" ", text)
    cleaned = _LIB_PHONE_AREA_RE.sub(" ", cleaned)
    cleaned = _LIB_PHONE_LOCAL_RE.sub(" ", cleaned)
    cleaned = _EMAIL_RE.sub(
        lambda m: " " if _is_official_library_email(m.group(0)) else m.group(0),
        cleaned,
    )
    return cleaned

def _clean_aliases(aliases: Sequence[str]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for raw in aliases:
        item = str(raw).strip()
        if not item or item in seen:
            continue
        seen.add(item)
        result.append(item)
    return result

def preset_pii_and_oneoff_guardrails(
    *,
    title: str,
    aliases: Sequence[str],
    applicability: str,
    body: str,
    policy_catalog: Any = None,
) -> list[str]:
    """Check preset text fields for unredacted PII and one-off reply phrasing."""
    reasons: list[str] = []
    clean_title = str(title).strip()
    cleaned_aliases = _clean_aliases(aliases)
    clean_applicability = str(applicability).strip()
    clean_body = str(body).strip()

    all_text = "\n".join([clean_title, *cleaned_aliases, clean_applicability, clean_body])
    stripped_for_pii = _strip_allowed_public_tokens(all_text, policy_catalog=policy_catalog)

    if _MOBILE_PHONE_RE.search(stripped_for_pii):
        reasons.append("检测到疑似个人手机号，请脱敏删除后再提交。")

    if _EMAIL_RE.search(stripped_for_pii):
        reasons.append("检测到疑似电子邮箱地址，请脱敏删除后再提交。")

    without_mobile = _MOBILE_PHONE_RE.sub(" ", stripped_for_pii)
    if _LONG_DIGITS_RE.search(without_mobile):
        reasons.append("检测到疑似学号、借阅证号、图书条码或证件号（8-18 位连续数字），请脱敏删除。")

    one_off_phrases = (
        policy_catalog.preset_and_redaction_guardrails.one_off_phrases
        if policy_catalog is not None
        else _ONE_OFF_PHRASES
    )
    matched_phrases = [phrase for phrase in one_off_phrases if phrase in all_text]
    if matched_phrases:
        reasons.append(
            "检测到一次性人工个案处理措辞（" + "、".join(matched_phrases) + "），请改写为通用规则说明。"
        )

    return reasons

def deterministic_preset_guardrails(
    *,
    mode: str,
    target_preset_id: str,
    preset_id: str,
    title: str,
    aliases: Sequence[str],
    applicability: str,
    body: str,
    catalog: PresetCatalog,
    policy_catalog: Any = None,
) -> list[str]:
    """Run deterministic format, collision, and PII/one-off leakage guardrails."""
    reasons: list[str] = []
    clean_mode = str(mode).strip()
    clean_target_id = str(target_preset_id).strip()
    clean_id = str(preset_id).strip()
    clean_title = str(title).strip()
    clean_applicability = str(applicability).strip()
    clean_body = str(body).strip()
    cleaned_aliases = _clean_aliases(aliases)

    if clean_mode not in {"create", "merge"}:
        reasons.append(f"发布模式无效（{clean_mode or '空'}），仅支持 create 或 merge。")

    if not _PRESET_ID_RE.match(clean_id):
        reasons.append("preset_id 格式不合法，须为 3-64 位字母、数字、下划线或短横线。")
    elif clean_id.lower() == "none":
        reasons.append("preset_id「none」为系统保留标识（表示未命中任何固定答案），请更换其他 ID。")

    if len(clean_title) < 2:
        reasons.append("标题不能为空且至少包含 2 个字符。")

    if len(clean_applicability) < 8:
        reasons.append("适用条件（applicability）过短，须至少 8 个字符以明确边界。")

    if len(clean_body) < 8:
        reasons.append("回复正文（body）过短，须至少 8 个字符。")

    if clean_mode == "merge":
        if not clean_target_id or catalog.get_by_id(clean_target_id) is None:
            reasons.append(f"并入目标模板不存在：{clean_target_id or '空'}。")
        elif clean_id != clean_target_id:
            reasons.append(f"并入模式下 preset_id（{clean_id}）必须与 target_preset_id（{clean_target_id}）一致。")
    elif clean_mode == "create":
        if clean_id and catalog.get_by_id(clean_id) is not None:
            reasons.append(f"preset_id「{clean_id}」已存在，请改用 merge 模式并入或更换新 ID。")

    valid_alias_count = 0
    seen_norm_aliases: set[str] = set()
    for alias in cleaned_aliases:
        norm = normalize_alias_text(alias)
        if not norm:
            reasons.append(f"别名「{alias}」去除标点后为空，请删除或修改。")
            continue
        if len(norm) <= 1:
            reasons.append(f"别名「{alias}」过短（单字易误触发），请使用更具体的短语。")
            continue
        valid_alias_count += 1
        if norm in seen_norm_aliases:
            continue
        seen_norm_aliases.add(norm)
        existing = catalog.match_exact(alias)
        if existing is not None:
            if not (clean_mode == "merge" and existing.preset_id == clean_target_id):
                reasons.append(
                    f"别名「{alias}」与已有模板「{existing.title}」（{existing.preset_id}）冲突。"
                )

    if valid_alias_count == 0:
        reasons.append("至少需要 1 个有效触发别名（aliases）。")

    reasons.extend(
        preset_pii_and_oneoff_guardrails(
            title=clean_title,
            aliases=cleaned_aliases,
            applicability=clean_applicability,
            body=clean_body,
            policy_catalog=policy_catalog,
        )
    )

    return reasons
