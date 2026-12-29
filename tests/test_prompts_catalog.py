"""Unit tests for dynamic Markdown LLM prompts (`support_backend.prompts`)."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from support_backend import llm_client
from support_backend.prompts import (
    MAX_PROMPT_BODY_CHARS,
    REQUIRED_SYSTEM_PROMPT_IDS,
    SYSTEM_PROMPT_MAP,
    SYSTEM_PROMPT_SPECS,
    PromptCatalog,
    render_prompt_markdown,
    render_prompt_placeholders,
    validate_prompt_markdown,
)

if __package__:
    from tests._prompts_catalog_fixtures import (
        CANONICAL_SYSTEM_IDS,
        EXPECTED_LITERAL_PROMPTS,
        SEED_PROMPTS_DIR,
        _PromptCatalogTestsSupport,
        _copy_seed_dir,
    )
else:
    from _prompts_catalog_fixtures import (
        CANONICAL_SYSTEM_IDS,
        EXPECTED_LITERAL_PROMPTS,
        SEED_PROMPTS_DIR,
        _PromptCatalogTestsSupport,
        _copy_seed_dir,
    )

class PromptCatalogTests(_PromptCatalogTestsSupport):
    def test_seed_files_match_system_specs_and_legacy_prompts_byte_for_byte(self) -> None:
        self.assertEqual(
            tuple(spec.prompt_id for spec in SYSTEM_PROMPT_SPECS),
            CANONICAL_SYSTEM_IDS,
        )
        self.assertEqual(set(SYSTEM_PROMPT_MAP.keys()), set(CANONICAL_SYSTEM_IDS))
        self.assertEqual(REQUIRED_SYSTEM_PROMPT_IDS, frozenset(CANONICAL_SYSTEM_IDS))

        seed_files = {p.stem for p in SEED_PROMPTS_DIR.glob("*.md")}
        self.assertEqual(seed_files - {"BASE"}, set(CANONICAL_SYSTEM_IDS))

        for spec in SYSTEM_PROMPT_SPECS:
            with self.subTest(prompt_id=spec.prompt_id):
                self.assertEqual(spec.slot, spec.prompt_id)
                seed_path = SEED_PROMPTS_DIR / f"{spec.prompt_id}.md"
                raw = seed_path.read_text(encoding="utf-8")
                rendered = render_prompt_markdown(
                    prompt_id=spec.prompt_id,
                    title=spec.title,
                    body=spec.default_body,
                    slot=spec.slot,
                    required=True,
                    enabled=True,
                    description=spec.description,
                    extra_meta=spec.default_extra_meta,
                )
                self.assertEqual(raw, rendered)
                self.assertEqual(raw.encode("utf-8"), rendered.encode("utf-8"))

                validation = validate_prompt_markdown(
                    raw,
                    expected_prompt_id=spec.prompt_id,
                )
                self.assertTrue(validation.ok, f"{spec.prompt_id}: {validation.errors}")
                self.assertEqual(validation.prompt_id, spec.prompt_id)
                self.assertEqual(validation.title, spec.title)
                self.assertEqual(validation.slot, spec.slot)
                self.assertTrue(validation.required)
                self.assertTrue(validation.enabled)
                self.assertEqual(validation.description, spec.description)
                self.assertEqual(validation.body, spec.default_body)
                self.assertEqual(validation.extra_meta, dict(spec.default_extra_meta))

                if spec.prompt_id in EXPECTED_LITERAL_PROMPTS:
                    expected = EXPECTED_LITERAL_PROMPTS[spec.prompt_id]
                    self.assertEqual(validation.body, expected)
                    self.assertEqual(
                        validation.body.encode("utf-8"),
                        expected.encode("utf-8"),
                    )

    def test_catalog_loads_seed_dir_cleanly_and_renders_all_structured_prompts_with_parity(
        self,
    ) -> None:
        catalog = PromptCatalog.from_dir(SEED_PROMPTS_DIR)

        self.assertEqual(catalog.load_errors, ())
        self.assertEqual(len(catalog.prompts), 8)
        self.assertEqual(len(catalog.system_prompts), 8)
        self.assertEqual(catalog.custom_prompts, ())
        self.assertEqual(
            tuple(doc.prompt_id for doc in catalog.prompts),
            CANONICAL_SYSTEM_IDS,
        )

        for spec in SYSTEM_PROMPT_SPECS:
            doc = catalog.get(spec.prompt_id)
            self.assertIsNotNone(doc)
            assert doc is not None
            self.assertEqual(doc.title, spec.title)
            self.assertEqual(doc.slot, spec.slot)
            self.assertTrue(doc.required)
            self.assertTrue(doc.enabled)
            self.assertFalse(doc.is_custom)
            self.assertFalse(doc.is_modified_from_default)
            self.assertEqual(doc.source_path, SEED_PROMPTS_DIR / f"{spec.prompt_id}.md")
            self.assertFalse(catalog.is_overridden(spec.prompt_id))
            self.assertEqual(catalog.get_prompt_text(spec.prompt_id), spec.default_body)

        self.assertIsNone(catalog.get("nonexistent_prompt"))
        self.assertEqual(catalog.get_prompt_text("nonexistent_prompt"), "")
        self.assertFalse(catalog.is_overridden("nonexistent_prompt"))

        # 1. Exact parity for Tier 1b decision questions across all flag combinations.
        sample_presets = [
            SimpleNamespace(
                preset_id="preset_hours",
                title="开闭馆时间",
                applicability="咨询桑浦山/东海岸校区开闭馆与自习室时间",
            ),
            {
                "preset_id": "preset_renew",
                "title": "图书续借规则",
                "applicability": "咨询借阅册数、天数及续借次数与操作",
            },
        ]
        for has_clarification_history in (False, True):
            for has_active_case in (False, True):
                with self.subTest(
                    has_clarification_history=has_clarification_history,
                    has_active_case=has_active_case,
                ):
                    rendered_q = catalog.render_tier1_decision_questions(
                        presets=sample_presets,
                        has_clarification_history=has_clarification_history,
                        has_active_case=has_active_case,
                    )
                    expected_route_criteria = {
                        "emergency": "读者正在经历或目击馆内真实突发安全、消防、医疗、治安或人身受困事件（如起火、漏电、爆管漏水、有人晕倒受伤、人身被反锁在馆内/电梯出不去）；查找消防/急救/安全类图书或论文、询问急救箱位置、储物柜/书包被锁或门禁卡/账号锁定一律不算 emergency。",
                        "public_qa": "公开信息咨询、借还续借预约/开闭馆规则查询或通用功能排障；只要业务意图明确（未说明校区或图书类别时默认按常规普通规则理解），直接匹配预设或进 Tier 2 检索，不要轻易反问澄清。",
                        "clarify": "仅当留言过于简略或存在根本歧义（例如只发「预约」「办证」「那个用不了」），不追问就无法判断对应哪种馆内业务时才选。",
                        "staff_action": SYSTEM_PROMPT_MAP["tier1_decision"].default_extra_meta["route_criteria"]["staff_action"],
                        "feedback": "读者提出具体的图书馆服务、环境、设施、活动改进建议、合理期许或表扬肯定（即使未出现「建议」「反馈」字样，或采用「不知道有没有机会……」「希望能……」等委婉语气，只要核心是建议或表扬而非业务规则咨询或现时故障投诉，即选此项）；购书荐购选 public_qa，要求人工核查个人记录/现场处置占座噪音或报错故障选 staff_action。",
                        "greeting": "读者仅打招呼、问候或试探客服是否在线（如「早上好」「老师好」「图书馆你好」「请问有人在吗」），不含具体业务咨询、反馈或投诉。",
                        "vague_complaint": SYSTEM_PROMPT_MAP["tier1_decision"].default_extra_meta["route_criteria"]["vague_complaint"],
                        "unknown": "无明确语义、纯闲聊、或完全超出图书馆服务与资源范围（非问候、非馆内体验抱怨）。",
                    }
                    if has_clarification_history:
                        expected_route_criteria["clarify"] += (
                            " 仅当本轮与历史追问属于同一问题时，另适用："
                            "已澄清过一次仍缺少核心业务意图（调用方将按单次澄清上限转 Fallback 待办）。"
                        )
                    expected_q: dict[str, dict[str, object]] = {
                        "route": {
                            "type": "choice",
                            "instructions": "判断读者留言的下一步客服路由。",
                            "criteria": expected_route_criteria,
                        },
                        "preset_id": {
                            "type": "choice",
                            "instructions": "判断是否有一条 `1.` 固定答案可直接完整回答读者诉求；若不完全适用务必选 none。",
                            "criteria": {
                                "preset_hours": "当读者询问的问题（含续借天数/次数/步骤、开闭馆时间或预约流程）被固定答案「开闭馆时间」正文与适用条件(咨询桑浦山/东海岸校区开闭馆与自习室时间)覆盖且无报错/异常诉求时选此项。",
                                "preset_renew": "当读者询问的问题（含续借天数/次数/步骤、开闭馆时间或预约流程）被固定答案「图书续借规则」正文与适用条件(咨询借阅册数、天数及续借次数与操作)覆盖且无报错/异常诉求时选此项。",
                                "none": "无适用固定答案（含报错排障、规则细节、适用条件外问题或无需固定答案）。",
                            },
                        },
                    }
                    if has_active_case:
                        expected_q["case_relation"] = {
                            "type": "choice",
                            "instructions": "结合 state.active_staff_case（读者当前或近期关联人工工单，状态可能为 open、replied 或近期 closed，含馆员最近回复）与最新留言 state.question，判断最新留言与该工单的关系。",
                            "criteria": {
                                "same_case_followup": "最新留言是对该工单（open、replied 或近期 closed）同一事项的追问、补充说明、确认细节、反馈操作结果或继续求助（例如问馆员刚提到的流程/小程序/时间细节、表示试了还是不行等）。",
                                "same_case_ack": "最新留言表示该工单问题已解决、向馆员致谢或确认收到，无需继续人工跟进（例如「约上了」「找到了」「明白了谢谢」「已解决」）。",
                                "new_topic": "最新留言是一个全新的、与该工单无关的独立咨询或问题（例如原工单问静音舱，最新留言问打印/借书/开馆时间/WiFi 等）。",
                            },
                        }
                    self.assertEqual(rendered_q, expected_q)
                    self.assertEqual(
                        list(rendered_q["route"]["criteria"].keys()),
                        [
                            "emergency",
                            "public_qa",
                            "clarify",
                            "staff_action",
                            "feedback",
                            "greeting",
                            "vague_complaint",
                            "unknown",
                        ],
                    )

        # 2. Exact byte-for-byte parity for Tier 1 chat wrapper against llm_client._build_chat_decision_prompts.
        questions_for_wrapper = catalog.render_tier1_decision_questions(
            presets=sample_presets,
            has_active_case=True,
        )
        legacy_sys_prompt, _ = llm_client._build_chat_decision_prompts(
            state={"question": "借书怎么续借"},
            questions=questions_for_wrapper,
        )
        schema_lines = [
            f'  "{qid}": {{"choice": one of {json.dumps(list(qspec["criteria"].keys()), ensure_ascii=False)}, "confidence": float 0.0..1.0}}'
            for qid, qspec in questions_for_wrapper.items()
        ]
        rendered_wrapper = catalog.render_tier1_chat_wrapper(",\n".join(schema_lines))
        self.assertEqual(rendered_wrapper, legacy_sys_prompt)
        self.assertEqual(rendered_wrapper.encode("utf-8"), legacy_sys_prompt.encode("utf-8"))

    def test_base_context_falls_back_for_existing_prompt_dirs(self) -> None:
        default = PromptCatalog.from_dir(None).base_context
        self.assertIn("桑浦山校区是本部", default)
        self.assertIn("东海岸校区是新校区", default)
        self.assertIn("图书预约", default)
        self.assertEqual(PromptCatalog.from_dir(SEED_PROMPTS_DIR).base_context, default)

        with tempfile.TemporaryDirectory() as tmp:
            prompts_dir = _copy_seed_dir(Path(tmp))
            base_path = prompts_dir / "BASE.md"
            base_path.unlink()
            old_catalog = PromptCatalog.from_dir(prompts_dir)
            self.assertEqual(old_catalog.base_context, default)
            self.assertEqual(old_catalog.load_errors, ())

            invalid_backgrounds = {
                "blank": b" \n",
                "invalid UTF-8": b"\xff",
                "overlong": b"x" * (MAX_PROMPT_BODY_CHARS + 1),
            }
            for reason, invalid in invalid_backgrounds.items():
                with self.subTest(reason=reason):
                    base_path.write_bytes(invalid)
                    catalog = PromptCatalog.from_dir(prompts_dir)
                    self.assertEqual(catalog.base_context, default)
                    self.assertEqual([error.filename for error in catalog.load_errors], ["BASE.md"])

    def test_tier2_keeps_base_override_separate_from_numbered_sources(self) -> None:
        background = "# 校区说明\n图书预约适用两校区 {source_count}"
        with tempfile.TemporaryDirectory() as tmp:
            prompts_dir = _copy_seed_dir(Path(tmp))
            (prompts_dir / "BASE.md").write_text(background, encoding="utf-8-sig")
            catalog = PromptCatalog.from_dir(prompts_dir)

        self.assertEqual(catalog.base_context, background)
        self.assertEqual(catalog.load_errors, ())
        sources = "[1] 可预约已借出的图书。"
        for allow_clarify in (True, False):
            with self.subTest(allow_clarify=allow_clarify):
                rendered = catalog.render_tier2_synthesis(
                    question="那怎么预约？",
                    clarification_context="读者补充：我在本部",
                    context_text=sources,
                    source_count=1,
                    allow_clarify=allow_clarify,
                )
                background_section, source_section = rendered.split("Sources (valid indices 1..1):\n", 1)
                self.assertIn(background, background_section)
                self.assertIn("Do not cite the background or use it as evidence.", background_section)
                self.assertIn("Ask about campus only if it changes the answer.", background_section)
                self.assertNotIn(background, source_section)
                self.assertTrue(source_section.startswith(sources))
                self.assertIn("读者补充：我在本部", source_section)
                self.assertIn("Only choose outcome='answered' when the Sources explicitly support", source_section)
                if not allow_clarify:
                    self.assertIn("Do NOT choose 'need_clarify'", source_section)

    def test_render_prompt_placeholders_preserves_json_braces_and_prevents_double_substitution(
        self,
    ) -> None:
        template = '{\n  "question": "{question}",\n  "unknown": "{keep_me}",\n  "nested": {"a": 1}\n}'
        rendered = render_prompt_placeholders(
            template,
            {
                "question": "What does {foo} and {keep_me} mean?",
                "foo": "SHOULD_NOT_APPEAR",
            },
        )
        self.assertEqual(
            rendered,
            '{\n  "question": "What does {foo} and {keep_me} mean?",\n  "unknown": "{keep_me}",\n  "nested": {"a": 1}\n}',
        )

        # Tier 2 synthesis stays safe even when user question or context contains `{foo}` or `{source_count}`!
        catalog = PromptCatalog.from_dir(SEED_PROMPTS_DIR)
        tricky_q = "为什么报错 {foo} 和 {source_count}？{\"k\": 1}"
        tricky_ctx = "参考：包含 {question} 与 {clarify_rule}"
        rendered_t2 = catalog.render_tier2_synthesis(
            question=tricky_q,
            clarification_context="补充 {extra_ctx}",
            context_text=tricky_ctx,
            source_count=2,
            allow_clarify=True,
        )
        self.assertIn(tricky_q, rendered_t2)
        self.assertIn(tricky_ctx, rendered_t2)
        self.assertIn("补充 {extra_ctx}", rendered_t2)

if __name__ == "__main__":
    from test_prompts_catalog_validation import PromptCatalogTestsValidation as _PromptCatalogTestsValidation
    from test_prompts_catalog_custom_prompts import PromptCatalogTestsCustomPrompts as _PromptCatalogTestsCustomPrompts
    from test_prompts_catalog_fallback_and_recovery import PromptCatalogTestsFallbackAndRecovery as _PromptCatalogTestsFallbackAndRecovery
    unittest.main()
