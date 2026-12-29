"""Static data and helpers for eval schema."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
import re
from typing import Any, Mapping, Sequence
import unicodedata
from .assets_migration import resolve_active_corpus_dirs, resolve_active_presets_dirs
from .filters import is_reader_closing_ack
from .knowledge import KnowledgeError, list_tier2_source_files
from .presets import PresetCatalog, split_frontmatter

_DEFAULT_EVAL_DIR = Path(__file__).resolve().parents[1] / "data" / "seed-assets" / "eval"

DEFAULT_EVAL_CASES_PATH = _DEFAULT_EVAL_DIR / "cases.jsonl"

VALID_SPLITS = frozenset({"dev", "holdout"})

VALID_CATEGORIES = frozenset(
    {"answer", "clarify", "staff", "abstain", "filter_guard", "case_continuity"}
)

VALID_ACTIONS = frozenset(
    {
        "answer",
        "clarify",
        "staff",
        "abstain",
        "emergency",
        "feedback",
        "greeting",
        "vague_complaint",
        "ignore",
        "case_followup",
        "case_ack_close",
    }
)

VALID_ABSTAIN_REASONS = frozenset({"", "permanent_abstain", "corpus_gap"})

VALID_FIXTURE_KINDS = frozenset({"", "active_clarification", "active_staff_case"})

INFRA_ERROR_STAGE_PATHS = frozenset(
    {"tier2_error_fallback", "tier2_unavailable_fallback"}
)

INFRA_ERROR_DECISION_ROUTES = frozenset({"timeout", "error"})

_TRAILING_COUNT_RE = re.compile(r"\s*[\(（]\s*\d+\s*[\)）]\s*$")

_HEADING_LINE_RE = re.compile(r"^#{1,6}[ \t]+(.+?)[ \t]*$")

_RAW_URL_RE = re.compile(r"(?:https?://|www\.)\S+", re.IGNORECASE)

_LONG_CITATION_FOOTER_RE = re.compile(
    r"具体请参考\s+(https?://\S+)\s+下的「([^」]+)」节。\s*$"
)

_LONG_CITATION_URL_ONLY_RE = re.compile(r"具体请参考\s+(https?://\S+)\s*。\s*$")

def normalize_section_title(title: str) -> str:
    """Normalize a Markdown heading while stripping dynamic trailing counts like '(15)'."""
    text = " ".join(unicodedata.normalize("NFKC", title or "").split()).strip()
    text = _TRAILING_COUNT_RE.sub("", text).strip()
    return text.casefold()

def normalize_match_text(text: str) -> str:
    """Normalize reply or fact text for deterministic substring checks."""
    return " ".join(unicodedata.normalize("NFKC", text or "").split()).casefold()

_NEGATION_STARTS = ("不", "未", "无", "没", "非", "别", "勿", "禁")

_NEGATION_PREFIXES = (
    "不",
    "不是",
    "不能",
    "不可",
    "不可以",
    "不得",
    "无需",
    "不用",
    "未",
    "无",
    "无法",
    "没",
    "没有",
    "非",
    "并非",
    "禁止",
)

def _has_unnegated_forbidden_phrase(norm_reply: str, norm_tok: str) -> bool:
    """Return True if *norm_tok* appears in *norm_reply* without an immediate negation prefix.

    Forbidden tokens that already begin with a negation cue (e.g. ``不可以``,
    ``不提供打印``) are matched literally. Positive forbidden tokens (e.g.
    ``支持ei``, ``提供论文查重``) are ignored when every occurrence is
    immediately preceded by a negation cue such as ``暂不`` or ``不``.
    """
    if not norm_tok:
        return False
    if norm_tok.startswith(_NEGATION_STARTS):
        return norm_tok in norm_reply

    start = 0
    while True:
        idx = norm_reply.find(norm_tok, start)
        if idx == -1:
            return False
        prefix = norm_reply[:idx].rstrip()
        if not prefix.endswith(_NEGATION_PREFIXES):
            return True
        start = idx + len(norm_tok)

@dataclass(frozen=True, slots=True)
class EvidenceRef:
    file_name: str
    section_title: str
    source_url: str = ""

    def to_dict(self) -> dict[str, str]:
        out = {"file_name": self.file_name, "section_title": self.section_title}
        if self.source_url:
            out["source_url"] = self.source_url
        return out

@dataclass(frozen=True, slots=True)
class EvalFixture:
    kind: str = ""  # "" | active_clarification | active_staff_case
    original_question: str = ""
    clarify_prompt: str = ""
    case_status: str = "replied"  # open | replied
    case_summary: str = ""
    recent_messages: tuple[dict[str, str], ...] = ()

    def to_dict(self) -> dict[str, Any]:
        if not self.kind:
            return {}
        if self.kind == "active_clarification":
            return {
                "kind": self.kind,
                "original_question": self.original_question,
                "clarify_prompt": self.clarify_prompt,
            }
        return {
            "kind": self.kind,
            "case_status": self.case_status,
            "case_summary": self.case_summary,
            "recent_messages": [dict(m) for m in self.recent_messages],
        }

@dataclass(frozen=True, slots=True)
class EvalCase:
    case_id: str
    split: str
    category: str
    intent_group: str
    question: str
    expected_action: str
    msg_type: str = "text"
    event: str = ""
    expected_filter_category: str = ""
    expect_exact_alias: bool | None = None
    expected_preset_ids: tuple[str, ...] = ()
    evidence_refs: tuple[EvidenceRef, ...] = ()
    must_include_any: tuple[tuple[str, ...], ...] = ()
    must_not_include: tuple[str, ...] = ()
    abstain_reason: str = ""
    gap_topic: str = ""
    gap_keywords: tuple[str, ...] = ()
    expect_staff_todo: bool | None = None
    fixture: EvalFixture = field(default_factory=EvalFixture)
    reference_points: tuple[str, ...] = ()
    notes: str = ""

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any], *, line_no: int = 0) -> EvalCase:
        prefix = f"line {line_no}: " if line_no else ""
        if not isinstance(raw, Mapping):
            raise ValueError(f"{prefix}record must be a JSON object")

        def req_str(key: str) -> str:
            val = raw.get(key)
            if not isinstance(val, str) or not val.strip():
                raise ValueError(f"{prefix}missing or empty string field '{key}'")
            return val.strip()

        case_id = req_str("case_id")
        split = req_str("split")
        category = req_str("category")
        intent_group = req_str("intent_group")
        expected_action = req_str("expected_action")

        msg_type = str(raw.get("msg_type", "text") or "text").strip()
        event = str(raw.get("event", "") or "").strip()
        question_raw = raw.get("question", "")
        if not isinstance(question_raw, str):
            raise ValueError(f"{prefix}case {case_id}: 'question' must be a string")
        question = question_raw.strip()
        if msg_type == "text" and not question:
            raise ValueError(f"{prefix}case {case_id}: text case requires non-empty 'question'")

        expected_filter_category = str(raw.get("expected_filter_category", "") or "").strip()
        expect_exact_alias_raw = raw.get("expect_exact_alias")
        if expect_exact_alias_raw is not None and not isinstance(expect_exact_alias_raw, bool):
            raise ValueError(f"{prefix}case {case_id}: 'expect_exact_alias' must be boolean or null")

        preset_ids_raw = raw.get("expected_preset_ids")
        if preset_ids_raw is None:
            preset_ids_raw = []
        if not isinstance(preset_ids_raw, list) or not all(isinstance(x, str) and x.strip() for x in preset_ids_raw):
            raise ValueError(f"{prefix}case {case_id}: 'expected_preset_ids' must be a list of strings")
        expected_preset_ids = tuple(x.strip() for x in preset_ids_raw)

        ev_raw = raw.get("evidence_refs")
        if ev_raw is None:
            ev_raw = []
        if not isinstance(ev_raw, list):
            raise ValueError(f"{prefix}case {case_id}: 'evidence_refs' must be a list")
        evidence_refs: list[EvidenceRef] = []
        for item in ev_raw:
            if not isinstance(item, Mapping):
                raise ValueError(f"{prefix}case {case_id}: evidence_ref must be an object")
            fn = str(item.get("file_name") or "").strip()
            sec = str(item.get("section_title") or "").strip()
            url = str(item.get("source_url") or "").strip()
            if not fn or not sec:
                raise ValueError(f"{prefix}case {case_id}: evidence_ref requires file_name and section_title")
            evidence_refs.append(EvidenceRef(file_name=fn, section_title=sec, source_url=url))

        mia_raw = raw.get("must_include_any")
        if mia_raw is None:
            mia_raw = []
        if not isinstance(mia_raw, list):
            raise ValueError(f"{prefix}case {case_id}: 'must_include_any' must be a list of synonym groups")
        must_include_any: list[tuple[str, ...]] = []
        for grp in mia_raw:
            if isinstance(grp, str) and grp.strip():
                must_include_any.append((grp.strip(),))
            elif isinstance(grp, list) and grp and all(isinstance(t, str) and t.strip() for t in grp):
                must_include_any.append(tuple(t.strip() for t in grp))
            else:
                raise ValueError(f"{prefix}case {case_id}: invalid synonym group in 'must_include_any'")

        mni_raw = raw.get("must_not_include")
        if mni_raw is None:
            mni_raw = []
        if not isinstance(mni_raw, list) or not all(isinstance(x, str) and x.strip() for x in mni_raw):
            raise ValueError(f"{prefix}case {case_id}: 'must_not_include' must be a list of strings")

        abstain_reason = str(raw.get("abstain_reason", "") or "").strip()
        gap_topic = str(raw.get("gap_topic", "") or "").strip()
        gap_kw_raw = raw.get("gap_keywords")
        if gap_kw_raw is None:
            gap_kw_raw = []
        if not isinstance(gap_kw_raw, list) or not all(isinstance(x, str) and x.strip() for x in gap_kw_raw):
            raise ValueError(f"{prefix}case {case_id}: 'gap_keywords' must be a list of strings")

        expect_staff_todo_raw = raw.get("expect_staff_todo")
        if expect_staff_todo_raw is not None and not isinstance(expect_staff_todo_raw, bool):
            raise ValueError(f"{prefix}case {case_id}: 'expect_staff_todo' must be boolean or null")

        fixture_raw = raw.get("fixture")
        fixture = EvalFixture()
        if fixture_raw:
            if not isinstance(fixture_raw, Mapping):
                raise ValueError(f"{prefix}case {case_id}: 'fixture' must be an object")
            fkind = str(fixture_raw.get("kind") or "").strip()
            if fkind not in VALID_FIXTURE_KINDS or not fkind:
                raise ValueError(f"{prefix}case {case_id}: unsupported fixture kind '{fkind}'")
            if fkind == "active_clarification":
                oq = str(fixture_raw.get("original_question") or "").strip()
                cp = str(fixture_raw.get("clarify_prompt") or "").strip()
                if not oq or not cp:
                    raise ValueError(f"{prefix}case {case_id}: active_clarification requires original_question & clarify_prompt")
                fixture = EvalFixture(kind=fkind, original_question=oq, clarify_prompt=cp)
            else:
                cs = str(fixture_raw.get("case_status") or "replied").strip().lower()
                if cs not in {"open", "replied"}:
                    raise ValueError(f"{prefix}case {case_id}: active_staff_case status must be open or replied")
                summary = str(fixture_raw.get("case_summary") or "").strip()
                msgs_raw = fixture_raw.get("recent_messages") or []
                if not summary or not isinstance(msgs_raw, list) or not msgs_raw:
                    raise ValueError(f"{prefix}case {case_id}: active_staff_case requires case_summary & recent_messages")
                msgs: list[dict[str, str]] = []
                for m in msgs_raw:
                    if not isinstance(m, Mapping):
                        raise ValueError(f"{prefix}case {case_id}: recent_messages entry must be an object")
                    role = str(m.get("role") or m.get("sender_role") or "").strip()
                    content = str(m.get("content") or "").strip()
                    if role not in {"reader", "staff"} or not content:
                        raise ValueError(f"{prefix}case {case_id}: recent_messages entry needs role(reader|staff) & content")
                    msgs.append({"role": role, "content": content})
                fixture = EvalFixture(
                    kind=fkind,
                    case_status=cs,
                    case_summary=summary,
                    recent_messages=tuple(msgs),
                )

        ref_pts_raw = raw.get("reference_points")
        if ref_pts_raw is None:
            ref_pts_raw = []
        if not isinstance(ref_pts_raw, list) or not all(isinstance(x, str) and x.strip() for x in ref_pts_raw):
            raise ValueError(f"{prefix}case {case_id}: 'reference_points' must be a list of strings")

        return cls(
            case_id=case_id,
            split=split,
            category=category,
            intent_group=intent_group,
            question=question,
            expected_action=expected_action,
            msg_type=msg_type,
            event=event,
            expected_filter_category=expected_filter_category,
            expect_exact_alias=expect_exact_alias_raw,
            expected_preset_ids=expected_preset_ids,
            evidence_refs=tuple(evidence_refs),
            must_include_any=tuple(must_include_any),
            must_not_include=tuple(x.strip() for x in mni_raw),
            abstain_reason=abstain_reason,
            gap_topic=gap_topic,
            gap_keywords=tuple(x.strip() for x in gap_kw_raw),
            expect_staff_todo=expect_staff_todo_raw,
            fixture=fixture,
            reference_points=tuple(x.strip() for x in ref_pts_raw),
            notes=str(raw.get("notes", "") or "").strip(),
        )

def eval_case_to_dict(case: EvalCase) -> dict[str, Any]:
    """Serialize an EvalCase back to canonical JSONL-compatible dict."""
    out: dict[str, Any] = {
        "case_id": case.case_id,
        "split": case.split,
        "category": case.category,
        "intent_group": case.intent_group,
        "question": case.question,
        "expected_action": case.expected_action,
    }
    if case.msg_type and case.msg_type != "text":
        out["msg_type"] = case.msg_type
    if case.event:
        out["event"] = case.event
    if case.expected_filter_category:
        out["expected_filter_category"] = case.expected_filter_category
    if case.expect_exact_alias is not None:
        out["expect_exact_alias"] = case.expect_exact_alias
    if case.expected_preset_ids:
        out["expected_preset_ids"] = list(case.expected_preset_ids)
    if case.evidence_refs:
        out["evidence_refs"] = [r.to_dict() for r in case.evidence_refs]
    if case.must_include_any:
        out["must_include_any"] = [list(g) for g in case.must_include_any]
    if case.must_not_include:
        out["must_not_include"] = list(case.must_not_include)
    if case.abstain_reason:
        out["abstain_reason"] = case.abstain_reason
    if case.gap_topic:
        out["gap_topic"] = case.gap_topic
    if case.gap_keywords:
        out["gap_keywords"] = list(case.gap_keywords)
    if case.expect_staff_todo is not None:
        out["expect_staff_todo"] = case.expect_staff_todo
    if case.fixture.kind:
        out["fixture"] = case.fixture.to_dict()
    if case.reference_points:
        out["reference_points"] = list(case.reference_points)
    if case.notes:
        out["notes"] = case.notes
    return out

def parse_eval_cases_jsonl(text: str, *, split: str = "all") -> list[EvalCase]:
    """Parse JSONL evaluation cases and optionally filter by split ('dev', 'holdout', 'all')."""
    if split not in {"all", "dev", "holdout"}:
        raise ValueError(f"Unsupported split filter: {split}")

    cases: list[EvalCase] = []
    # JSONL records end at LF, including when a JSON string contains Unicode separators.
    for idx, raw_line in enumerate((text or "").split("\n"), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValueError(f"line {idx}: invalid JSON ({exc.msg})") from None
        case = EvalCase.from_dict(obj, line_no=idx)
        if split == "all" or case.split == split:
            cases.append(case)
    return cases

def serialize_eval_cases_jsonl(cases: Sequence[EvalCase]) -> str:
    """Serialize a sequence of EvalCase instances to canonical JSONL text."""
    lines = [
        json.dumps(eval_case_to_dict(case), ensure_ascii=False)
        for case in cases
    ]
    return "\n".join(lines) + ("\n" if lines else "")

def load_eval_cases(path: Path, *, split: str = "all") -> list[EvalCase]:
    """Load JSONL evaluation cases and optionally filter by split ('dev', 'holdout', 'all')."""
    if split not in {"all", "dev", "holdout"}:
        raise ValueError(f"Unsupported split filter: {split}")
    if not path.is_file():
        raise FileNotFoundError(f"Eval cases file not found: {path}")
    return parse_eval_cases_jsonl(path.read_text(encoding="utf-8"), split=split)

@dataclass(frozen=True, slots=True)
class ValidationReport:
    errors: tuple[str, ...]
    corpus_gap_warnings: tuple[str, ...]
    total_cases: int
    split_counts: dict[str, int]
    category_counts: dict[str, int]

    @property
    def ok(self) -> bool:
        return len(self.errors) == 0

def _scan_corpus_headers(
    corpus_dir: Path,
    *,
    dynamic_corpus_dir: Path | None = None,
) -> list[tuple[str, str, str, str]]:
    """Lightweight pure-Python scanner over `0.*` corpus docs (avoids LlamaIndex/NLTK startup).

    Returns ``(file_name, doc_title, section_title, source_url)`` tuples.
    """
    active_corpus, active_dynamic = resolve_active_corpus_dirs(
        corpus_dir, dynamic_corpus_dir
    )
    try:
        files = list_tier2_source_files(active_corpus, dynamic_corpus_dir=active_dynamic)
    except KnowledgeError as exc:
        if exc.code not in {"corpus_empty", "corpus_missing"}:
            raise
        return []
    entries: list[tuple[str, str, str, str]] = []
    for file_path in files:
        raw = file_path.read_text(encoding="utf-8")
        meta, body = split_frontmatter(raw)
        if not body:
            continue
        source_url = str(meta.get("source") or "").strip()
        raw_title = str(meta.get("title") or "").strip()
        doc_title = raw_title or file_path.stem.removeprefix("0.").strip() or file_path.stem

        in_fence = False
        has_preamble = False
        found_heading = False
        sections: list[str] = []
        for line in body.splitlines():
            stripped = line.strip()
            if stripped.startswith("```") or stripped.startswith("~~~"):
                in_fence = not in_fence
                continue
            if not in_fence:
                match = _HEADING_LINE_RE.match(line)
                if match is not None:
                    found_heading = True
                    sections.append(match.group(1).strip())
                    continue
            if not found_heading and stripped:
                has_preamble = True
        if has_preamble or not sections:
            sections.insert(0, doc_title or "正文")
        for section_title in sections:
            entries.append((file_path.name, doc_title, section_title, source_url))
    return entries

def validate_eval_cases(
    cases: Sequence[EvalCase],
    *,
    corpus_dir: Path,
    dynamic_corpus_dir: Path | None = None,
    dynamic_presets_dir: Path | None = None,
    split: str = "all",
) -> ValidationReport:
    """Validate the whole bank and report counts and warnings for the selected split."""
    if split != "all" and split not in VALID_SPLITS:
        raise ValueError(f"Unsupported split filter: {split}")

    errors: list[str] = []
    gap_warnings: list[str] = []
    seen_ids: set[str] = set()
    intent_splits: dict[str, set[str]] = {}
    split_counts: dict[str, int] = {"dev": 0, "holdout": 0}
    category_counts: dict[str, int] = {}
    total_cases = 0

    active_static_presets, active_dynamic_presets = resolve_active_presets_dirs(
        corpus_dir, dynamic_presets_dir
    )
    preset_catalog = PresetCatalog.from_corpus_dirs(active_static_presets, active_dynamic_presets)
    valid_preset_ids = {p.preset_id for p in preset_catalog.presets}

    corpus_sections_by_file: dict[str, set[str]] = {}
    corpus_urls_by_file: dict[str, set[str]] = {}
    corpus_searchable_headers: list[tuple[str, str]] = []
    for file_name, doc_title, section_title, source_url in _scan_corpus_headers(
        corpus_dir, dynamic_corpus_dir=dynamic_corpus_dir
    ):
        corpus_sections_by_file.setdefault(file_name, set()).add(
            normalize_section_title(section_title)
        )
        if source_url:
            corpus_urls_by_file.setdefault(file_name, set()).add(source_url)
        corpus_searchable_headers.append(
            (file_name, normalize_match_text(f"{file_name} {doc_title} {section_title}"))
        )
    preset_searchable_titles: list[tuple[str, str]] = [
        (
            p.preset_id,
            normalize_match_text(" ".join([p.title, *p.aliases])),
        )
        for p in preset_catalog.presets
    ]

    for case in cases:
        if case.case_id in seen_ids:
            errors.append(f"{case.case_id}: duplicate case_id")
        seen_ids.add(case.case_id)

        valid_split = case.split in VALID_SPLITS
        if not valid_split:
            errors.append(f"{case.case_id}: invalid split '{case.split}'")
        intent_splits.setdefault(case.intent_group, set()).add(case.split)

        selected = split == "all" or case.split == split
        if selected:
            total_cases += 1
            if valid_split:
                split_counts[case.split] += 1
            category_counts[case.category] = category_counts.get(case.category, 0) + 1

        if case.category not in VALID_CATEGORIES:
            errors.append(f"{case.case_id}: invalid category '{case.category}'")

        if case.expected_action not in VALID_ACTIONS:
            errors.append(f"{case.case_id}: invalid expected_action '{case.expected_action}'")

        if case.abstain_reason not in VALID_ABSTAIN_REASONS:
            errors.append(f"{case.case_id}: invalid abstain_reason '{case.abstain_reason}'")

        if case.expected_action == "answer" and not case.expected_preset_ids and not case.evidence_refs:
            errors.append(f"{case.case_id}: answer case must specify expected_preset_ids or evidence_refs")

        for pid in case.expected_preset_ids:
            if pid not in valid_preset_ids:
                errors.append(f"{case.case_id}: unknown preset_id '{pid}'")

        for ref in case.evidence_refs:
            file_sections = corpus_sections_by_file.get(ref.file_name)
            if file_sections is None:
                errors.append(f"{case.case_id}: evidence file '{ref.file_name}' not found in 0.* corpus")
                continue
            norm_sec = normalize_section_title(ref.section_title)
            if norm_sec not in file_sections:
                errors.append(
                    f"{case.case_id}: section '{ref.section_title}' not found in '{ref.file_name}'"
                )
            if ref.source_url:
                valid_urls = corpus_urls_by_file.get(ref.file_name, set())
                if valid_urls and ref.source_url not in valid_urls:
                    errors.append(
                        f"{case.case_id}: source_url '{ref.source_url}' mismatches '{ref.file_name}'"
                    )

        if case.abstain_reason == "corpus_gap":
            if not case.gap_topic:
                errors.append(f"{case.case_id}: corpus_gap case requires non-empty gap_topic")
            if not selected:
                continue
            keywords = case.gap_keywords or ((case.gap_topic,) if case.gap_topic else ())
            for kw in keywords:
                norm_kw = normalize_match_text(kw)
                if not norm_kw:
                    continue
                matched_sources: list[str] = []
                for fn, hdr in corpus_searchable_headers:
                    if norm_kw in hdr:
                        matched_sources.append(fn)
                for pid, ptext in preset_searchable_titles:
                    if norm_kw in ptext:
                        matched_sources.append(f"preset:{pid}")
                if matched_sources:
                    uniq = ", ".join(sorted(set(matched_sources)))
                    gap_warnings.append(
                        f"{case.case_id} (gap_topic={case.gap_topic}): keyword '{kw}' now appears in [{uniq}]; consider upgrading to 'answer'"
                    )
                    break

    for group, splits in sorted(intent_splits.items()):
        if len(splits) > 1:
            errors.append(f"intent_group '{group}' leaks across splits: {sorted(splits)}")

    return ValidationReport(
        errors=tuple(errors),
        corpus_gap_warnings=tuple(gap_warnings),
        total_cases=total_cases,
        split_counts=split_counts,
        category_counts=category_counts,
    )

def validated_eval_cases_for_split(
    cases: list[EvalCase],
    *,
    corpus_dir: Path,
    dynamic_corpus_dir: Path | None = None,
    dynamic_presets_dir: Path | None = None,
    split: str,
) -> list[EvalCase]:
    """Reject an invalid bank before selecting cases for a model-backed evaluation."""
    validation = validate_eval_cases(
        cases,
        corpus_dir=corpus_dir,
        dynamic_corpus_dir=dynamic_corpus_dir,
        dynamic_presets_dir=dynamic_presets_dir,
        split=split,
    )
    if not validation.ok:
        raise ValueError("；".join(validation.errors[:3]))
    return cases if split == "all" else [case for case in cases if case.split == split]

def map_pipeline_outcome_to_action(
    *,
    filter_category: str,
    stage_path: str = "",
    decision_route: str = "",
    active_case_status: str = "",
    text: str = "",
    require_decision_model: bool = False,
    filter_rule_catalog: Any = None,
) -> tuple[str, bool]:
    """Map Filter/SupportResponder outputs to (canonical_action, is_infra_error)."""
    if stage_path in INFRA_ERROR_STAGE_PATHS:
        return "infra_error", True
    if decision_route in INFRA_ERROR_DECISION_ROUTES:
        return "infra_error", True
    if require_decision_model and decision_route == "unconfigured":
        return "infra_error", True

    if filter_category == "emergency":
        return "emergency", False
    if filter_category == "feedback":
        return "feedback", False
    if filter_category == "greeting":
        return "greeting", False
    if filter_category in {"invalid", "unsupported"}:
        if active_case_status == "replied" and is_reader_closing_ack(
            text, rule_catalog=filter_rule_catalog
        ):
            return "case_ack_close", False
        return "ignore", False

    if stage_path in {"decision_emergency", "tier2_emergency"}:
        return "emergency", False
    if stage_path == "decision_feedback":
        return "feedback", False
    if stage_path == "decision_greeting":
        return "greeting", False
    if stage_path == "decision_vague_complaint":
        return "vague_complaint", False
    if stage_path in {"exact_alias", "decision_preset", "tier2_short", "tier2_long"}:
        return "answer", False
    if stage_path in {"decision_clarify", "tier2_clarify"}:
        return "clarify", False
    if stage_path in {
        "decision_case_followup",
        "fallback_case_followup",
        "reopened_closed_case_followup",
        "staff_case_appended",
    }:
        return "case_followup", False
    if stage_path == "decision_case_ack_close":
        return "case_ack_close", False
    if stage_path in {"decision_staff", "tier2_staff", "clarify_limit_fallback"}:
        return "staff", False
    if stage_path in {"tier2_fallback", "decision_unknown_fallback"}:
        return "abstain", False

    return stage_path or filter_category or "unknown", False
