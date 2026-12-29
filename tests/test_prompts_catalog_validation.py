from __future__ import annotations

import unittest
from support_backend.prompts import (
    MAX_PROMPT_BODY_CHARS,
    MAX_PROMPT_FILE_BYTES,
    SYSTEM_PROMPT_MAP,
    TIER1_CASE_RELATION_KEYS,
    TIER1_ROUTE_CRITERIA_KEYS,
    render_prompt_markdown,
    validate_prompt_markdown,
)

if __package__:
    from tests._prompts_catalog_fixtures import (
        _PromptCatalogTestsSupport,
    )
else:
    from _prompts_catalog_fixtures import (
        _PromptCatalogTestsSupport,
    )

class PromptCatalogTestsValidation(_PromptCatalogTestsSupport):
    def test_validate_prompt_markdown_enforces_placeholders_and_structured_keys(self) -> None:
        # 1. Missing {schema_lines} in tier1_decision_chat_wrapper.
        bad_wrapper = render_prompt_markdown(
            prompt_id="tier1_decision_chat_wrapper",
            title="Wrapper",
            body="No schema placeholder here.",
        )
        res_wrapper = validate_prompt_markdown(bad_wrapper)
        self.assertFalse(res_wrapper.ok)
        self.assertTrue(any("{schema_lines}" in err for err in res_wrapper.errors))

        # 2. Missing placeholders or rules in tier2_rag_synthesis.
        t2_spec = SYSTEM_PROMPT_MAP["tier2_rag_synthesis"]
        for missing_token in (
            "{source_count}",
            "{context_text}",
            "{question}",
            "{extra_ctx}",
            "{clarify_rule}",
        ):
            bad_body = t2_spec.default_body.replace(missing_token, "MISSING")
            bad_t2 = render_prompt_markdown(
                prompt_id="tier2_rag_synthesis",
                title=t2_spec.title,
                body=bad_body,
                extra_meta=t2_spec.default_extra_meta,
            )
            res = validate_prompt_markdown(bad_t2)
            self.assertFalse(res.ok)
            self.assertTrue(any(missing_token in err for err in res.errors))

        for missing_rule in ("clarify_allowed_rule", "clarify_exhausted_rule"):
            bad_meta = dict(t2_spec.default_extra_meta)
            bad_meta[missing_rule] = "   "
            bad_t2 = render_prompt_markdown(
                prompt_id="tier2_rag_synthesis",
                title=t2_spec.title,
                body=t2_spec.default_body,
                extra_meta=bad_meta,
            )
            res = validate_prompt_markdown(bad_t2)
            self.assertFalse(res.ok)
            self.assertTrue(any(missing_rule in err for err in res.errors))

        bad_extra_ctx = dict(t2_spec.default_extra_meta)
        bad_extra_ctx["extra_ctx_template"] = "no placeholder"
        res_extra_ctx = validate_prompt_markdown(
            render_prompt_markdown(
                prompt_id="tier2_rag_synthesis",
                title=t2_spec.title,
                body=t2_spec.default_body,
                extra_meta=bad_extra_ctx,
            )
        )
        self.assertFalse(res_extra_ctx.ok)
        self.assertTrue(any("extra_ctx_template" in err for err in res_extra_ctx.errors))

        # 3. tier1_decision required fields, placeholders, and keys.
        t1_spec = SYSTEM_PROMPT_MAP["tier1_decision"]
        for required_str_key in (
            "route_instructions",
            "preset_instructions",
            "preset_none_criteria",
            "case_relation_instructions",
        ):
            bad_meta = {
                k: (dict(v) if isinstance(v, dict) else v)
                for k, v in t1_spec.default_extra_meta.items()
            }
            bad_meta[required_str_key] = ""
            res = validate_prompt_markdown(
                render_prompt_markdown(
                    prompt_id="tier1_decision",
                    title=t1_spec.title,
                    body=t1_spec.default_body,
                    extra_meta=bad_meta,
                )
            )
            self.assertFalse(res.ok)
            self.assertTrue(any(required_str_key in err for err in res.errors))

        for bad_tpl in ("缺少占位符", "仅有{title}", "仅有{applicability}"):
            bad_meta = {
                k: (dict(v) if isinstance(v, dict) else v)
                for k, v in t1_spec.default_extra_meta.items()
            }
            bad_meta["preset_item_template"] = bad_tpl
            res = validate_prompt_markdown(
                render_prompt_markdown(
                    prompt_id="tier1_decision",
                    title=t1_spec.title,
                    body=t1_spec.default_body,
                    extra_meta=bad_meta,
                )
            )
            self.assertFalse(res.ok)
            self.assertTrue(any("preset_item_template" in err for err in res.errors))

        for route_key in TIER1_ROUTE_CRITERIA_KEYS:
            bad_meta = {
                k: (dict(v) if isinstance(v, dict) else v)
                for k, v in t1_spec.default_extra_meta.items()
            }
            del bad_meta["route_criteria"][route_key]
            res = validate_prompt_markdown(
                render_prompt_markdown(
                    prompt_id="tier1_decision",
                    title=t1_spec.title,
                    body=t1_spec.default_body,
                    extra_meta=bad_meta,
                )
            )
            self.assertFalse(res.ok)
            self.assertTrue(any(route_key in err for err in res.errors))

        for case_key in TIER1_CASE_RELATION_KEYS:
            bad_meta = {
                k: (dict(v) if isinstance(v, dict) else v)
                for k, v in t1_spec.default_extra_meta.items()
            }
            bad_meta["case_relation_criteria"][case_key] = "  "
            res = validate_prompt_markdown(
                render_prompt_markdown(
                    prompt_id="tier1_decision",
                    title=t1_spec.title,
                    body=t1_spec.default_body,
                    extra_meta=bad_meta,
                )
            )
            self.assertFalse(res.ok)
            self.assertTrue(any(case_key in err for err in res.errors))

    def test_validate_prompt_markdown_rejects_all_invalid_inputs(self) -> None:
        self.assertFalse(validate_prompt_markdown("").ok)
        self.assertFalse(validate_prompt_markdown("   \n\t  ").ok)

        huge_raw = '---\nid: "custom_big"\ntitle: "大文件"\n---\n' + (
            "a" * (MAX_PROMPT_FILE_BYTES + 1)
        )
        huge_res = validate_prompt_markdown(huge_raw)
        self.assertFalse(huge_res.ok)
        self.assertTrue(any("过大" in err for err in huge_res.errors))

        self.assertFalse(validate_prompt_markdown("纯正文没有 frontmatter").ok)
        self.assertFalse(validate_prompt_markdown('---\nid: "abc"\ntitle: "t"\n无闭合').ok)
        self.assertFalse(validate_prompt_markdown("---\n---\n正文").ok)
        self.assertFalse(validate_prompt_markdown("---\n- item1\n- item2\n---\n正文").ok)
        self.assertFalse(validate_prompt_markdown("---\nid: [broken\n---\n正文").ok)

        for bad_id in (
            "",
            "A",
            "a",
            "Upper_Case",
            "_leading",
            "-leading",
            "bad space",
            "../evil",
            "中文id",
            "a" * 49,
        ):
            raw = render_prompt_markdown(prompt_id=bad_id, title="测试", body="正文")
            res = validate_prompt_markdown(raw)
            self.assertFalse(res.ok, f"Expected bad id {bad_id!r} to be rejected")

        valid_custom = render_prompt_markdown(prompt_id="custom_one", title="测试", body="正文")
        mismatch = validate_prompt_markdown(valid_custom, expected_prompt_id="custom_two")
        self.assertFalse(mismatch.ok)
        self.assertTrue(any("不一致" in err for err in mismatch.errors))

        dup = validate_prompt_markdown(
            valid_custom,
            existing_ids=("custom_one",),
            allow_overwrite=False,
        )
        self.assertFalse(dup.ok)
        self.assertTrue(any("已存在" in err for err in dup.errors))
        self.assertTrue(
            validate_prompt_markdown(
                valid_custom,
                existing_ids=("custom_one",),
                allow_overwrite=True,
            ).ok
        )

        self.assertFalse(validate_prompt_markdown('---\nid: "custom_one"\n---\n正文\n').ok)
        self.assertFalse(
            validate_prompt_markdown(
                render_prompt_markdown(prompt_id="custom_one", title="有标题", body="   ")
            ).ok
        )

        # Exact char boundary (32,000 chars) vs over limit (32,001 chars).
        exact_limit = "字" * MAX_PROMPT_BODY_CHARS
        over_limit = exact_limit + "a"
        ok_boundary = validate_prompt_markdown(
            render_prompt_markdown(prompt_id="boundary_ok", title="边界测试", body=exact_limit)
        )
        self.assertTrue(ok_boundary.ok)
        self.assertEqual(ok_boundary.body_chars, MAX_PROMPT_BODY_CHARS)

        too_long = validate_prompt_markdown(
            render_prompt_markdown(prompt_id="boundary_over", title="超长测试", body=over_limit)
        )
        self.assertFalse(too_long.ok)
        self.assertEqual(too_long.body_chars, MAX_PROMPT_BODY_CHARS + 1)
        self.assertTrue(any(str(MAX_PROMPT_BODY_CHARS) in err for err in too_long.errors))

        # Dangerous HTML tags (raw and unicode-escaped in YAML scalar / extra_meta).
        for payload in (
            "请看 <script>alert(1)</script>",
            "嵌入 <IFRAME src='x'></iframe>",
            "样式 <style>body{display:none}</style>",
            "对象 <object data='x'></object>",
            "媒体 <embed src='x'/>",
        ):
            res = validate_prompt_markdown(
                render_prompt_markdown(prompt_id="xss_test", title="安全测试", body=payload)
            )
            self.assertFalse(res.ok)
            self.assertTrue(any("HTML" in err for err in res.errors))

        escaped_title = '---\nid: "xss_escaped"\ntitle: "\\u003cscript\\u003e"\n---\n正常正文\n'
        res_escaped = validate_prompt_markdown(escaped_title)
        self.assertFalse(res_escaped.ok)
        self.assertTrue(any("HTML" in err for err in res_escaped.errors))

        escaped_extra = (
            '---\nid: "xss_extra"\ntitle: "正常标题"\n'
            'nested:\n  note: "\\u003ciframe src=x\\u003e"\n---\n正常正文\n'
        )
        res_extra = validate_prompt_markdown(escaped_extra)
        self.assertFalse(res_extra.ok)
        self.assertTrue(any("HTML" in err for err in res_extra.errors))

        reserved_slot = render_prompt_markdown(
            prompt_id="my_custom",
            title="自定义",
            body="正文",
            slot="clarify_question",
        )
        res_slot = validate_prompt_markdown(reserved_slot)
        self.assertFalse(res_slot.ok)
        self.assertTrue(any("系统必需槽位" in err for err in res_slot.errors))

        loose_system = (
            '---\nid: "clarify_question"\ntitle: "自定义追问"\nslot: "custom"\nrequired: false\n---\n请问您想咨询什么业务？\n'
        )
        res_sys = validate_prompt_markdown(loose_system)
        self.assertTrue(res_sys.ok)
        self.assertEqual(res_sys.slot, "clarify_question")
        self.assertTrue(res_sys.required)
        self.assertGreaterEqual(len(res_sys.warnings), 2)

if __name__ == "__main__":
    unittest.main()
