import contextlib
import io
import logging
import os
import stat
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from llama_index.core.schema import NodeWithScore, TextNode
from rag_poc.cli import (
    ABSTENTION_TEXT,
    DEFAULT_CORPUS_DIR,
    DEFAULT_INDEX_DIR,
    DEFAULT_MIN_SCORE,
    DEFAULT_NLTK_DATA_DIR,
    PoCError,
    RagStageError,
    RagResponder,
    _env_path,
    build_index,
    citation_source_references,
    configure_nltk_data_cache,
    main,
    source_reference,
    strip_model_links,
    synthesize_if_supported,
)

from _rag_cli_fixtures import (
    _OfflineHelperTestsSupport,
)

class OfflineHelperTestsCitationsAndIndex(_OfflineHelperTestsSupport):
    def test_source_reference_uses_corpus_relative_path_and_available_page(self):
        with tempfile.TemporaryDirectory() as temporary_dir:
            corpus = Path(temporary_dir)
            metadata = {
                "file_path": str(corpus / "rules" / "hours.pdf"),
                "file_name": "hours.pdf",
                "page_label": "4",
            }
            self.assertEqual(
                source_reference(2, metadata, corpus),
                "[2] rules/hours.pdf — 第 4 页",
            )

    def test_source_reference_preserves_page_zero(self):
        with tempfile.TemporaryDirectory() as temporary_dir:
            corpus = Path(temporary_dir)
            self.assertEqual(
                source_reference(
                    1,
                    {"file_path": str(corpus / "guide.pdf"), "page_number": 0},
                    corpus,
                ),
                "[1] guide.pdf — 第 0 页",
            )
            self.assertEqual(
                source_reference(
                    2,
                    {"file_path": str(corpus / "guide.pdf"), "page_label": "", "page": 0},
                    corpus,
                ),
                "[2] guide.pdf — 第 0 页",
            )

    def test_citation_numbers_follow_returned_source_nodes_and_metadata(self):
        with tempfile.TemporaryDirectory() as temporary_dir:
            corpus = Path(temporary_dir)
            source_nodes = [
                NodeWithScore(
                    node=TextNode(
                        text="Source 1:\nThe library opens at nine.",
                        metadata={
                            "file_path": str(corpus / "rules" / "hours.pdf"),
                            "file_name": "hours.pdf",
                            "page_label": "4",
                        },
                    ),
                    score=0.8,
                ),
                NodeWithScore(
                    node=TextNode(
                        text="Source 2:\nHours are listed here.",
                        metadata={
                            "file_path": str(corpus / "guide.md"),
                            "file_name": "guide.md",
                            "heading": "Hours",
                        },
                    ),
                    score=0.7,
                ),
            ]

            self.assertEqual(
                citation_source_references(source_nodes, corpus),
                [
                    '[1] rules/hours.pdf — 第 4 页 — “The library opens at nine.”',
                    '[2] guide.md — Hours — “Hours are listed here.”',
                ],
            )

            mismatched = NodeWithScore(
                node=TextNode(text="Source 2:\nWrong numbering", metadata={}),
                score=0.5,
            )
            with self.assertRaisesRegex(PoCError, "编号"):
                citation_source_references([mismatched], corpus)

    def test_same_file_chunk_citations_include_distinct_truncated_excerpts(self):
        with tempfile.TemporaryDirectory() as temporary_dir:
            corpus = Path(temporary_dir)
            source_path = corpus / "guide.md"
            source_nodes = [
                NodeWithScore(
                    node=TextNode(
                        text="Source 1:\nFirst chunk covers opening hours.",
                        metadata={"file_path": str(source_path), "file_name": "guide.md"},
                    ),
                    score=0.8,
                ),
                NodeWithScore(
                    node=TextNode(
                        text="Source 2:\nSecond chunk covers overdue notices.",
                        metadata={"file_path": str(source_path), "file_name": "guide.md"},
                    ),
                    score=0.7,
                ),
            ]

            references = citation_source_references(source_nodes, corpus)

            self.assertEqual(
                references,
                [
                    '[1] guide.md — “First chunk covers opening hours.”',
                    '[2] guide.md — “Second chunk covers overdue notices.”',
                ],
            )
            self.assertNotEqual(
                references[0].split(" — “", 1)[1],
                references[1].split(" — “", 1)[1],
            )

    def test_empty_or_invalid_citation_content_is_rejected(self):
        with tempfile.TemporaryDirectory() as temporary_dir:
            corpus = Path(temporary_dir)
            metadata = {"file_path": str(corpus / "guide.md"), "file_name": "guide.md"}
            empty = NodeWithScore(
                node=TextNode(text="Source 1:\n  \t\n", metadata=metadata), score=0.8
            )
            with self.assertRaisesRegex(PoCError, "文本摘录"):
                citation_source_references([empty], corpus)

            invalid_prefix = NodeWithScore(
                node=TextNode(text="Source 2:\nSome source text", metadata=metadata), score=0.8
            )
            with self.assertRaisesRegex(PoCError, "编号"):
                citation_source_references([invalid_prefix], corpus)

    def test_citation_excerpt_is_truncated_by_unicode_character_count(self):
        with tempfile.TemporaryDirectory() as temporary_dir:
            corpus = Path(temporary_dir)
            excerpt = "甲" * 45
            node = NodeWithScore(
                node=TextNode(
                    text=f"Source 1:\n{excerpt}",
                    metadata={"file_path": str(corpus / "guide.md")},
                ),
                score=0.8,
            )

            reference = citation_source_references([node], corpus)[0]

            rendered_excerpt = reference.split(" — “", 1)[1][:-1]
            self.assertEqual(len(rendered_excerpt), 40)
            self.assertTrue(rendered_excerpt.endswith("…"))

    def test_low_score_path_retrieves_once_and_skips_synthesis(self):
        class RecordingQueryEngine:
            def __init__(self, scores):
                self.nodes = [SimpleNamespace(score=score) for score in scores]
                self.retrieve_calls = 0
                self.synthesize_calls = 0

            def retrieve(self, query_bundle):
                self.retrieve_calls += 1
                return self.nodes

            def synthesize(self, query_bundle, nodes):
                self.synthesize_calls += 1
                self.synthesized_nodes = nodes
                return object()

        query = object()
        below_threshold = RecordingQueryEngine([0.19, 0.08])
        self.assertIsNone(
            synthesize_if_supported(below_threshold, query, DEFAULT_MIN_SCORE)
        )
        self.assertEqual(below_threshold.retrieve_calls, 1)
        self.assertEqual(below_threshold.synthesize_calls, 0)

        sufficient = RecordingQueryEngine([0.8, 0.1])
        self.assertIsNotNone(
            synthesize_if_supported(sufficient, query, DEFAULT_MIN_SCORE)
        )
        self.assertEqual(sufficient.retrieve_calls, 1)
        self.assertEqual(sufficient.synthesize_calls, 1)
        self.assertEqual(sufficient.synthesized_nodes, sufficient.nodes[:1])

    def test_retrieval_and_synthesis_errors_have_distinct_safe_stages(self):
        secret_detail = "private endpoint and credential detail"

        class RetrieveFailure:
            def retrieve(self, _query):
                raise RuntimeError(secret_detail)

        with self.assertRaises(RagStageError) as retrieval_error:
            synthesize_if_supported(RetrieveFailure(), object(), DEFAULT_MIN_SCORE)
        self.assertEqual(retrieval_error.exception.code, "embedding_retrieval_failed")
        self.assertEqual(retrieval_error.exception.cause_type, "RuntimeError")
        self.assertNotIn(secret_detail, str(retrieval_error.exception))

        class SynthesisFailure:
            def retrieve(self, _query):
                return [SimpleNamespace(score=0.9)]

            def synthesize(self, _query, _nodes):
                raise RuntimeError(secret_detail)

        with self.assertRaises(RagStageError) as synthesis_error:
            synthesize_if_supported(SynthesisFailure(), object(), DEFAULT_MIN_SCORE)
        self.assertEqual(synthesis_error.exception.code, "llm_synthesis_failed")
        self.assertEqual(synthesis_error.exception.cause_type, "RuntimeError")
        self.assertNotIn(secret_detail, str(synthesis_error.exception))

    def test_citation_errors_are_reported_as_citation_validation(self):
        class Response:
            source_nodes = []

            def __str__(self):
                return "synthetic answer"

        responder = object.__new__(RagResponder)
        responder.query_engine = object()
        responder.min_score = DEFAULT_MIN_SCORE
        responder.corpus_dir = Path("unused-corpus")
        responder._query_lock = threading.Lock()
        with patch("rag_poc.cli.synthesize_if_supported", return_value=Response()):
            with patch(
                "rag_poc.cli.citation_source_references",
                side_effect=PoCError("citation source numbering mismatch"),
            ):
                with self.assertRaises(RagStageError) as caught:
                    responder.answer("synthetic question")
        self.assertEqual(caught.exception.code, "citation_validation_failed")
        self.assertIn("numbering mismatch", str(caught.exception))

    def test_answer_rejects_citation_numbers_absent_from_returned_sources(self):
        source = NodeWithScore(
            node=TextNode(text="Source 1:\n周一开门。", metadata={"file_name": "hours.md"}),
            score=0.8,
        )

        class Response:
            source_nodes = [source]
            answer = "周一开门[1]。"

            def __str__(self):
                return self.answer

        responder = object.__new__(RagResponder)
        responder.query_engine = object()
        responder.min_score = DEFAULT_MIN_SCORE
        responder.corpus_dir = Path("unused-corpus")
        responder._query_lock = threading.Lock()
        response = Response()
        with patch("rag_poc.cli.synthesize_if_supported", return_value=response):
            self.assertIn('[1] hours.md — “周一开门。”', responder.answer("何时开门？"))
            for answer in ("周一开门[1]，周二也开门[2]。", "周一开门。", "周一开门[0]。"):
                response.answer = answer
                with self.subTest(answer=answer):
                    with self.assertRaises(RagStageError) as caught:
                        responder.answer("何时开门？")
                    self.assertEqual(caught.exception.code, "citation_validation_failed")
            response.answer = ABSTENTION_TEXT
            self.assertEqual(responder.answer("何时开门？"), ABSTENTION_TEXT)

    def test_model_urls_are_removed_from_answer(self):
        answer = "详情见 [馆藏页面](https://example.org/page) 或 https://example.org/raw"
        sanitized = strip_model_links(answer)
        self.assertNotIn("https://", sanitized)
        self.assertIn("馆藏页面", sanitized)
        self.assertIn("[外部链接已省略]", sanitized)
        self.assertNotIn("www.example", strip_model_links("[页面](www.example.com)"))

    def test_strip_model_links_preserves_adjacent_chinese_text(self):
        answer = "请访问https://lib.stu.edu.cn/hours?campus=main查看开放时间，或www.example.com/guide了解详情。"
        sanitized = strip_model_links(answer)
        self.assertEqual(
            sanitized,
            "请访问[外部链接已省略]查看开放时间，或[外部链接已省略]了解详情。",
        )

    def test_strip_model_links_preserves_citations_and_surrounding_parens_or_punctuation(self):
        self.assertEqual(
            strip_model_links("详情见 https://lib.stu.edu.cn/guide[1] 与 (https://lib.stu.edu.cn/faq)."),
            "详情见 [外部链接已省略][1] 与 ([外部链接已省略]).",
        )
        self.assertEqual(
            strip_model_links("见(https://lib.stu.edu.cn/guide)[2]"),
            "见([外部链接已省略])[2]",
        )
        self.assertEqual(
            strip_model_links("见(https://en.wikipedia.org/wiki/Library_(book)),"),
            "见([外部链接已省略]),",
        )

    def test_empty_env_paths_fall_back_to_defaults_instead_of_cwd(self):
        with patch.dict(
            os.environ,
            {
                "RAG_NLTK_DATA_DIR": "",
                "RAG_INDEX_DIR": "   ",
                "RAG_CORPUS_DIR": "",
            },
            clear=False,
        ):
            self.assertEqual(_env_path("RAG_NLTK_DATA_DIR", DEFAULT_NLTK_DATA_DIR), DEFAULT_NLTK_DATA_DIR)
            self.assertEqual(_env_path("RAG_INDEX_DIR", DEFAULT_INDEX_DIR), DEFAULT_INDEX_DIR)
            self.assertEqual(_env_path("RAG_CORPUS_DIR", DEFAULT_CORPUS_DIR), DEFAULT_CORPUS_DIR)

    def test_configure_nltk_data_cache_populates_preexisting_empty_directory(self):
        from llama_index.core.utils import globals_helper
        from nltk import data as nltk_data

        prior_env = os.environ.get("NLTK_DATA")
        prior_nltk_paths = list(nltk_data.path)
        prior_helper_state = (
            globals_helper._nltk_data_dir,
            globals_helper._stopwords,
            globals_helper._punkt_tokenizer,
        )
        try:
            with tempfile.TemporaryDirectory() as temporary_dir:
                empty_cache = Path(temporary_dir) / "nltk_data"
                empty_cache.mkdir(mode=0o700)
                configure_nltk_data_cache(empty_cache)
                self.assertTrue((empty_cache / "corpora" / "stopwords").is_dir())
                self.assertTrue((empty_cache / "tokenizers" / "punkt_tab").is_dir())
        finally:
            nltk_data.path[:] = prior_nltk_paths
            (
                globals_helper._nltk_data_dir,
                globals_helper._stopwords,
                globals_helper._punkt_tokenizer,
            ) = prior_helper_state
            if prior_env is None:
                os.environ.pop("NLTK_DATA", None)
            else:
                os.environ["NLTK_DATA"] = prior_env

    def test_configure_nltk_data_cache_repairs_missing_resource_in_partial_directory(self):
        import shutil

        from llama_index.core import Document
        from llama_index.core.node_parser import SentenceSplitter
        from llama_index.core.utils import globals_helper
        from nltk import data as nltk_data

        prior_env = os.environ.get("NLTK_DATA")
        prior_nltk_paths = list(nltk_data.path)
        prior_helper_state = (
            globals_helper._nltk_data_dir,
            globals_helper._stopwords,
            globals_helper._punkt_tokenizer,
        )
        try:
            with tempfile.TemporaryDirectory() as temporary_dir:
                cache = Path(temporary_dir) / "nltk_data"
                configure_nltk_data_cache(cache)
                shutil.rmtree(cache / "tokenizers" / "punkt_tab")

                configure_nltk_data_cache(cache)

                self.assertTrue((cache / "corpora" / "stopwords").is_dir())
                self.assertTrue((cache / "tokenizers" / "punkt_tab" / "english").is_dir())
                nodes = SentenceSplitter(
                    chunk_size=128, chunk_overlap=0
                ).get_nodes_from_documents(
                    [Document(text="The library opens at nine. It closes at five.")],
                    show_progress=False,
                )
                self.assertTrue(nodes)
        finally:
            nltk_data.path[:] = prior_nltk_paths
            (
                globals_helper._nltk_data_dir,
                globals_helper._stopwords,
                globals_helper._punkt_tokenizer,
            ) = prior_helper_state
            if prior_env is None:
                os.environ.pop("NLTK_DATA", None)
            else:
                os.environ["NLTK_DATA"] = prior_env

    def test_main_restores_logging_disable_level(self):
        logging.disable(logging.NOTSET)
        with patch("rag_poc.cli.load_dotenv"), patch.dict(os.environ, {}, clear=True):
            with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
                status = main(["check-config", "--only-config"])
        self.assertEqual(status, 1)
        self.assertEqual(logging.root.manager.disable, logging.NOTSET)

    def test_build_index_stages_and_swaps_atomically(self):
        with tempfile.TemporaryDirectory() as temporary_dir:
            root = Path(temporary_dir)
            corpus = root / "corpus"
            corpus.mkdir()
            (corpus / "doc.md").write_text("Library hours", encoding="utf-8")
            index_dir = root / "index"
            index_dir.mkdir()
            os.chmod(index_dir, 0o750)
            (index_dir / "old.json").write_text("old", encoding="utf-8")

            env_values = {
                "RAG_EMBEDDING_API_BASE": "https://embed.example/v1",
                "RAG_EMBEDDING_API_KEY": "embed-key",
                "RAG_EMBEDDING_MODEL": "embed-model",
            }
            seen_persist_dirs: list[Path] = []

            class FakeStorageContext:
                def persist(self, *, persist_dir: str):
                    p = Path(persist_dir)
                    seen_persist_dirs.append(p)
                    sub = p / "nested"
                    sub.mkdir(mode=0o700)
                    docstore = p / "docstore.json"
                    docstore.write_text("new", encoding="utf-8")
                    os.chmod(docstore, 0o600)
                    nested_file = sub / "shard.json"
                    nested_file.write_text("shard", encoding="utf-8")
                    os.chmod(nested_file, 0o600)

            fake_index = SimpleNamespace(storage_context=FakeStorageContext())
            with (
                patch.dict(os.environ, env_values, clear=False),
                patch("rag_poc.cli.configure_nltk_data_cache"),
                patch("rag_poc.cli._embedding_model", return_value=object()),
                patch("llama_index.core.SimpleDirectoryReader") as reader_cls,
                patch("llama_index.core.node_parser.SentenceSplitter") as splitter_cls,
                patch("llama_index.core.VectorStoreIndex", return_value=fake_index),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                reader_cls.return_value.load_data.return_value = [object()]
                splitter_cls.return_value.get_nodes_from_documents.return_value = [object()]
                build_index(corpus, index_dir)

            self.assertEqual(len(seen_persist_dirs), 1)
            self.assertNotEqual(seen_persist_dirs[0], index_dir)
            self.assertEqual(seen_persist_dirs[0].parent, index_dir.parent)
            self.assertTrue((index_dir / "docstore.json").is_file())
            self.assertFalse((index_dir / "old.json").exists())
            # Preserves pre-existing index_dir mode and sets readable file/subdir perms.
            self.assertEqual(stat.S_IMODE(index_dir.stat().st_mode), 0o750)
            self.assertEqual(stat.S_IMODE((index_dir / "docstore.json").stat().st_mode), 0o644)
            self.assertEqual(stat.S_IMODE((index_dir / "nested").stat().st_mode), 0o755)
            self.assertEqual(stat.S_IMODE((index_dir / "nested" / "shard.json").stat().st_mode), 0o644)

            # Fresh target dir defaults to 0o755 and files to 0o644 (not mkdtemp's 0o700).
            fresh_dir = root / "fresh_index"
            with (
                patch.dict(os.environ, env_values, clear=False),
                patch("rag_poc.cli.configure_nltk_data_cache"),
                patch("rag_poc.cli._embedding_model", return_value=object()),
                patch("llama_index.core.SimpleDirectoryReader") as reader_cls,
                patch("llama_index.core.node_parser.SentenceSplitter") as splitter_cls,
                patch("llama_index.core.VectorStoreIndex", return_value=fake_index),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                reader_cls.return_value.load_data.return_value = [object()]
                splitter_cls.return_value.get_nodes_from_documents.return_value = [object()]
                build_index(corpus, fresh_dir)
            self.assertEqual(stat.S_IMODE(fresh_dir.stat().st_mode), 0o755)
            self.assertEqual(stat.S_IMODE((fresh_dir / "docstore.json").stat().st_mode), 0o644)

    def test_build_index_rolls_back_on_base_exception_and_unlinks_symlink_backup(self):
        with tempfile.TemporaryDirectory() as temporary_dir:
            root = Path(temporary_dir)
            corpus = root / "corpus"
            corpus.mkdir()
            (corpus / "doc.md").write_text("Library hours", encoding="utf-8")
            env_values = {
                "RAG_EMBEDDING_API_BASE": "https://embed.example/v1",
                "RAG_EMBEDDING_API_KEY": "embed-key",
                "RAG_EMBEDDING_MODEL": "embed-model",
            }

            class FakeStorageContext:
                def persist(self, *, persist_dir: str):
                    (Path(persist_dir) / "docstore.json").write_text("new", encoding="utf-8")

            fake_index = SimpleNamespace(storage_context=FakeStorageContext())

            # BaseException (KeyboardInterrupt) on swap must restore original target_dir.
            index_dir = root / "index"
            index_dir.mkdir()
            (index_dir / "keep.json").write_text("original", encoding="utf-8")
            real_replace = os.replace
            replace_calls = 0

            def interrupting_replace(src, dst):
                nonlocal replace_calls
                replace_calls += 1
                if replace_calls == 2:
                    raise KeyboardInterrupt("interrupted during swap")
                return real_replace(src, dst)

            with (
                patch.dict(os.environ, env_values, clear=False),
                patch("rag_poc.cli.configure_nltk_data_cache"),
                patch("rag_poc.cli._embedding_model", return_value=object()),
                patch("llama_index.core.SimpleDirectoryReader") as reader_cls,
                patch("llama_index.core.node_parser.SentenceSplitter") as splitter_cls,
                patch("llama_index.core.VectorStoreIndex", return_value=fake_index),
                patch("rag_poc.cli.os.replace", side_effect=interrupting_replace),
            ):
                reader_cls.return_value.load_data.return_value = [object()]
                splitter_cls.return_value.get_nodes_from_documents.return_value = [object()]
                with self.assertRaises(KeyboardInterrupt):
                    build_index(corpus, index_dir)
            self.assertEqual((index_dir / "keep.json").read_text(encoding="utf-8"), "original")

            # Replacing a symlink target_dir unlinks the symlink backup without touching its target.
            link_target = root / "external_dir"
            link_target.mkdir()
            (link_target / "untouched.txt").write_text("safe", encoding="utf-8")
            symlink_index = root / "symlink_index"
            symlink_index.symlink_to(link_target)
            with (
                patch.dict(os.environ, env_values, clear=False),
                patch("rag_poc.cli.configure_nltk_data_cache"),
                patch("rag_poc.cli._embedding_model", return_value=object()),
                patch("llama_index.core.SimpleDirectoryReader") as reader_cls,
                patch("llama_index.core.node_parser.SentenceSplitter") as splitter_cls,
                patch("llama_index.core.VectorStoreIndex", return_value=fake_index),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                reader_cls.return_value.load_data.return_value = [object()]
                splitter_cls.return_value.get_nodes_from_documents.return_value = [object()]
                build_index(corpus, symlink_index)
            self.assertFalse(symlink_index.is_symlink())
            self.assertTrue((symlink_index / "docstore.json").is_file())
            self.assertEqual((link_target / "untouched.txt").read_text(encoding="utf-8"), "safe")

if __name__ == "__main__":
    unittest.main()
