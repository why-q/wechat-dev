"""Tests for Step 3: presets, `/v1/systemone` client, `0.` chunking, clarification, and fallback."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from support_backend import (
    PresetCatalog,
    PresetDocument,
    build_chunks_from_corpus,
    format_grounded_answer,
    normalize_alias_text,
)
from support_backend.knowledge import KnowledgeError, list_tier2_source_files

class PresetsAndKnowledgeTests(unittest.TestCase):
    def test_exact_alias_normalization_and_collision_guard(self):
        self.assertEqual(normalize_alias_text("　图书续借？？！～～... "), "图书续借")
        catalog = PresetCatalog.from_corpus_dir(Path("rag-poc/corpus"))
        self.assertGreaterEqual(len(catalog.presets), 3)

        self.assertEqual(catalog.match_exact("图书续借？！").preset_id, "preset_book_renewal")
        self.assertEqual(catalog.match_exact("  图书馆几点关门？ ").preset_id, "preset_opening_hours")
        self.assertEqual(catalog.match_exact("我要预约图书～").preset_id, "preset_book_reservation")

        # Troubleshooting or ambiguous queries MUST NOT falsely match exact aliases.
        self.assertIsNone(catalog.match_exact("图书续借出问题了"))
        self.assertIsNone(catalog.match_exact("预约"))
        self.assertIsNone(catalog.match_exact("静音舱怎么预约"))
        self.assertIsNone(catalog.match_exact("校外读者证续借"))

        with self.assertRaises(ValueError):
            PresetCatalog(
                [
                    PresetDocument("p1", "A", ("续借",), "", "body1", Path("1.a.md")),
                    PresetDocument("p2", "B", ("续借？",), "", "body2", Path("1.b.md")),
                ]
            )

    def test_zero_only_corpus_chunking_strips_yaml_and_preserves_citations(self):
        chunks = build_chunks_from_corpus(Path("rag-poc/corpus"))
        self.assertGreater(len(chunks), 20)
        file_names = {c.file_name for c in chunks}
        self.assertTrue(all(name.startswith("0.") for name in file_names))
        self.assertNotIn("1. 图书续借.md", file_names)
        self.assertNotIn("9. 本馆简介.md", file_names)

        for c in chunks:
            self.assertTrue(c.source_url.startswith("https://"))
            self.assertTrue(c.header_path.startswith("/"))
            self.assertTrue(c.section_title)
            self.assertNotIn("tags:\n", c.text)

    def test_corpus_discovery_and_chunk_reads_do_not_follow_symlinks(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            corpus = root / "corpus"
            dynamic = root / "dynamic"
            corpus.mkdir()
            dynamic.mkdir()
            outside = root / "private.md"
            outside.write_text("private fixture", encoding="utf-8")
            public = corpus / "0. public.md"
            public.write_text("public opening hours", encoding="utf-8")
            (dynamic / public.name).symlink_to(outside)
            (corpus / "0. internal.md").symlink_to(public)
            swapped = corpus / "0. swapped.md"
            swapped.write_text("normal document before discovery", encoding="utf-8")

            with self.assertRaises(KnowledgeError) as rejected_link:
                list_tier2_source_files(corpus, dynamic)
            self.assertEqual(rejected_link.exception.code, "corpus_symlink")
            (dynamic / public.name).unlink()
            (corpus / "0. internal.md").unlink()
            self.assertEqual(list_tier2_source_files(corpus, dynamic), [public, swapped])

            def swap_after_discovery(*args, **kwargs):
                files = list_tier2_source_files(*args, **kwargs)
                swapped.unlink()
                swapped.symlink_to(outside)
                return files

            with patch("support_backend.knowledge_corpus.list_tier2_source_files", side_effect=swap_after_discovery):
                chunks = build_chunks_from_corpus(corpus, dynamic_corpus_dir=dynamic)
            self.assertEqual({chunk.file_name for chunk in chunks}, {public.name})
            self.assertIn("public opening hours", chunks[0].text)

            alias = root / "alias"
            alias.symlink_to(root, target_is_directory=True)
            with self.assertRaises(KnowledgeError) as rejected:
                list_tier2_source_files(alias / "corpus")
            self.assertEqual(rejected.exception.code, "corpus_missing")

    def test_empty_frontmatter_preserves_sections_across_horizontal_rule(self):
        with tempfile.TemporaryDirectory() as tmp:
            corpus = Path(tmp)
            (corpus / "0. 时刻表.md").write_bytes(
                "\ufeff--- \r\n---\t\r\n# 开馆\r\n\r\n周一开门。\r\n\r\n---\r\n\r\n# 闭馆\r\n\r\n周日闭馆。\r\n".encode("utf-8")
            )
            chunks = build_chunks_from_corpus(corpus)
        sections = {chunk.section_title: chunk.text for chunk in chunks}
        self.assertIn("周一开门。", sections.get("开馆", ""))
        self.assertIn("周日闭馆。", sections.get("闭馆", ""))

    def test_long_and_short_grounded_answer_formatting(self):
        short_out, is_long_1 = format_grounded_answer(
            answer="日常每天 8:00 至 22:00 开放。",
            short_conclusion="日常 8:00–22:00 开放。",
            source_url="https://www.lib.stu.edu.cn/article-11.html",
            section_title="图书借还",
            long_threshold=100,
        )
        self.assertFalse(is_long_1)
        self.assertEqual(short_out, "日常每天 8:00 至 22:00 开放。")

        long_out, is_long_2 = format_grounded_answer(
            answer="这是一段很长的详细说明。" * 30 + " 还带了模型瞎编链接 https://fake.example/123",
            short_conclusion="预约图书归还后保留3天，请登录系统操作（详见 https://fake.example/123）。",
            source_url="https://www.lib.stu.edu.cn/article-11.html",
            section_title="预约图书",
            long_threshold=80,
        )
        self.assertTrue(is_long_2)
        self.assertNotIn("fake.example", long_out)
        self.assertIn("具体请参考 https://www.lib.stu.edu.cn/article-11.html 下的「预约图书」节。", long_out)

    def test_strip_model_urls_preserves_adjacent_chinese_text(self):
        from support_backend.knowledge import strip_model_urls

        self.assertEqual(
            strip_model_urls("详见https://fake.example/123，请携带校园卡办理"),
            "详见[链接已核对省略]，请携带校园卡办理",
        )
        self.assertEqual(
            strip_model_urls("访问www.fake.example/path了解详情"),
            "访问[链接已核对省略]了解详情",
        )
        self.assertEqual(
            strip_model_urls("（详见 https://fake.example/guide?a=1&b=2）。"),
            "（详见 [链接已核对省略]）。",
        )

if __name__ == "__main__":
    from test_step3_responder_system_one_client_loopback import SystemOneClientLoopbackTests as _SystemOneClientLoopbackTests
    from test_step3_responder_step3_orchestration import Step3OrchestrationTests as _Step3OrchestrationTests
    from test_step3_responder_staff_chat_responder import StaffChatResponderTests as _StaffChatResponderTests
    from test_step3_responder_triage_and_scheduler import PipelineFiltersAndKnowledgeRegressionTests as _PipelineFiltersAndKnowledgeRegressionTests
    from test_step3_responder_knowledge_bootstrap import PipelineFiltersAndKnowledgeRegressionTestsKnowledgeBootstrap as _PipelineFiltersAndKnowledgeRegressionTestsKnowledgeBootstrap
    from test_step3_responder_case_emergency_transitions import PipelineFiltersAndKnowledgeRegressionTestsCaseEmergencyTransitions as _PipelineFiltersAndKnowledgeRegressionTestsCaseEmergencyTransitions
    from test_step3_responder_case_closure_and_followups import PipelineFiltersAndKnowledgeRegressionTestsCaseClosureAndFollowups as _PipelineFiltersAndKnowledgeRegressionTestsCaseClosureAndFollowups
    from test_step3_responder_scheduler_recovery import PipelineFiltersAndKnowledgeRegressionTestsSchedulerRecovery as _PipelineFiltersAndKnowledgeRegressionTestsSchedulerRecovery
    from test_step3_responder_model_and_embedding_config import PipelineFiltersAndKnowledgeRegressionTestsModelAndEmbeddingConfig as _PipelineFiltersAndKnowledgeRegressionTestsModelAndEmbeddingConfig
    from test_step3_responder_knowledge_client_runtime import PipelineFiltersAndKnowledgeRegressionTestsKnowledgeClientRuntime as _PipelineFiltersAndKnowledgeRegressionTestsKnowledgeClientRuntime
    from test_step3_responder_rag_preset_auto_scan import RagPresetAutoScanTests as _RagPresetAutoScanTests
    unittest.main()
