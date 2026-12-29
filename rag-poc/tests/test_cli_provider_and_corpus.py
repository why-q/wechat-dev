import contextlib
import io
import os
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from rag_poc.cli import (
    ABSTENTION_TEXT,
    DEFAULT_MIN_SCORE,
    ApiConfig,
    PoCError,
    RagStageError,
    RagResponder,
    configure_nltk_data_cache,
    main,
    qualifying_sources,
    supported_corpus_files,
    validate_chunk_settings,
)

from _rag_cli_fixtures import (
    _OfflineHelperTestsSupport,
)

class OfflineHelperTests(_OfflineHelperTestsSupport):
    def test_rag_responder_uses_bounded_provider_requests(self):
        config = ApiConfig(
            llm_api_base="https://chat.example/v1",
            llm_api_key="chat-secret",
            llm_model="chat-model",
            embedding_api_base="https://embed.example/v1",
            embedding_api_key="embedding-secret",
            embedding_model="embed-model",
        )
        fake_settings = SimpleNamespace(embed_model=None, llm=None)
        with (
            patch("rag_poc.cli.load_api_config", return_value=config),
            patch("llama_index.core.Settings", new=fake_settings),
            patch("rag_poc.cli.configure_nltk_data_cache"),
            patch("rag_poc.cli._embedding_model") as embedding_factory,
            patch("rag_poc.cli._llm_model") as llm_factory,
            patch("rag_poc.cli.load_index", return_value=object()),
            patch(
                "llama_index.core.query_engine.CitationQueryEngine.from_args",
                return_value=object(),
            ) as from_args,
        ):
            RagResponder(index_dir=Path("unused-index"), corpus_dir=Path("unused-corpus"))

        embedding_factory.assert_called_once_with(
            config, timeout=30.0, max_retries=0
        )
        llm_factory.assert_called_once_with(
            config, timeout=30.0, max_retries=0
        )
        self.assertIs(from_args.call_args.kwargs["llm"], llm_factory.return_value)
        self.assertIs(from_args.call_args.kwargs["embed_model"], embedding_factory.return_value)
        self.assertIsNone(fake_settings.embed_model)
        self.assertIsNone(fake_settings.llm)

    def test_rag_responder_serializes_concurrent_model_queries(self):
        responder = object.__new__(RagResponder)
        responder.query_engine = object()
        responder.min_score = DEFAULT_MIN_SCORE
        responder.corpus_dir = Path("unused-corpus")
        responder._query_lock = threading.Lock()
        first_entered = threading.Event()
        second_entered = threading.Event()
        release_first = threading.Event()
        active = 0
        max_active = 0
        calls = 0
        guard = threading.Lock()
        answers = []
        errors = []

        def synthesize(*_args):
            nonlocal active, max_active, calls
            with guard:
                calls += 1
                call = calls
                active += 1
                max_active = max(max_active, active)
            if call == 1:
                first_entered.set()
                release_first.wait(2)
            else:
                second_entered.set()
            with guard:
                active -= 1
            return None

        def answer():
            try:
                answers.append(responder.answer("合成问题"))
            except Exception as error:
                errors.append(error)

        with patch("rag_poc.cli.synthesize_if_supported", side_effect=synthesize):
            first = threading.Thread(target=answer)
            second = threading.Thread(target=answer)
            first.start()
            self.assertTrue(first_entered.wait(1))
            second.start()
            self.assertFalse(second_entered.wait(0.05))
            release_first.set()
            self.assertTrue(second_entered.wait(1))
            first.join(2)
            second.join(2)

        self.assertFalse(first.is_alive() or second.is_alive())
        self.assertEqual(errors, [])
        self.assertEqual(answers, [ABSTENTION_TEXT, ABSTENTION_TEXT])
        self.assertEqual(max_active, 1)

    def test_rag_responder_blank_question_raises_rag_stage_error(self):
        responder = object.__new__(RagResponder)
        responder.query_engine = object()
        responder.min_score = DEFAULT_MIN_SCORE
        responder.corpus_dir = Path("unused-corpus")
        responder._query_lock = threading.Lock()
        with self.assertRaises(RagStageError) as caught:
            responder.answer("   \t\n ")
        self.assertEqual(caught.exception.code, "empty_question")
        self.assertIsInstance(caught.exception, PoCError)

    def test_empty_or_unsupported_corpus_fails_before_any_api_setup(self):
        with tempfile.TemporaryDirectory() as temporary_dir:
            corpus = Path(temporary_dir)
            with self.assertRaisesRegex(PoCError, "语料目录为空"):
                supported_corpus_files(corpus)

            (corpus / "scan.png").write_bytes(b"not a supported corpus file")
            with self.assertRaises(PoCError) as caught:
                supported_corpus_files(corpus)
            self.assertIn("没有受支持的文件", str(caught.exception))

    def test_supported_files_are_pdf_text_or_markdown(self):
        with tempfile.TemporaryDirectory() as temporary_dir:
            corpus = Path(temporary_dir)
            pdf = corpus / "book.PDF"
            markdown = corpus / "guide.md"
            unsupported = corpus / "image.png"
            for path in (pdf, markdown, unsupported):
                path.write_bytes(b"local test fixture")

            self.assertEqual(
                supported_corpus_files(corpus),
                [pdf, markdown],
            )

    def test_index_uses_only_tier2_in_project_corpus_and_keeps_custom_corpus_generic(self):
        with tempfile.TemporaryDirectory() as temporary_dir:
            root = Path(temporary_dir)
            project = root / "corpus"
            custom = root / "custom"
            nested = custom / "nested"
            project.mkdir()
            nested.mkdir(parents=True)
            public = project / "0. public.md"
            guide = nested / "guide.TXT"
            for path in (public, guide, project / "1. preset.md", project / "9. background.md"):
                path.write_text("synthetic corpus fixture", encoding="utf-8")
            outside = root / "outside"
            outside.mkdir()
            private = outside / "0. outside.md"
            private.write_text("private fixture", encoding="utf-8")
            for directory in (project, custom):
                (directory / "0. linked.md").symlink_to(private)
                (directory / "outside").symlink_to(outside, target_is_directory=True)

            with (
                patch("rag_poc.cli.DEFAULT_CORPUS_DIR", project),
                patch("rag_poc.cli.load_dotenv"),
                patch("rag_poc.cli.load_api_config"),
                patch("rag_poc.cli.configure_nltk_data_cache"),
                patch("rag_poc.cli._embedding_model"),
                patch("llama_index.core.SimpleDirectoryReader") as reader,
                patch("llama_index.core.node_parser.SentenceSplitter"),
                patch("llama_index.core.VectorStoreIndex"),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                index_dir = root / "index"
                self.assertEqual(main(["index", "--index-dir", str(index_dir)]), 0)
                self.assertEqual(reader.call_args.kwargs["input_files"], [str(public)])
                self.assertEqual(main(["index", "--corpus", str(custom), "--index-dir", str(index_dir)]), 0)
                self.assertEqual(reader.call_args.kwargs["input_files"], [str(guide)])

            alias = root / "alias"
            alias.symlink_to(root, target_is_directory=True)
            for directory in (custom / "outside", alias / "custom"):
                with self.assertRaisesRegex(PoCError, "符号链接"):
                    supported_corpus_files(directory)

    def test_chunk_overlap_must_be_smaller_than_chunk(self):
        validate_chunk_settings(512, 80)
        with self.assertRaisesRegex(PoCError, "--chunk-overlap"):
            validate_chunk_settings(128, 128)

    def test_private_nltk_cache_allows_sentence_splitter_and_reuses_copy(self):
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
                english_dir = cache / "corpora" / "stopwords" / "english"
                tokenizer_dir = cache / "tokenizers" / "punkt_tab" / "english"
                files = [
                    path
                    for root in (english_dir, tokenizer_dir)
                    for path in root.rglob("*")
                    if path.is_file()
                ]
                self.assertTrue(files)
                self.assertEqual({path.stat().st_nlink for path in files}, {1})
                self.assertEqual({path.stat().st_mode & 0o777 for path in files}, {0o600})
                self.assertEqual(cache.stat().st_mode & 0o777, 0o700)
                first_inode = files[0].stat().st_ino

                nodes = SentenceSplitter(
                    chunk_size=128, chunk_overlap=0
                ).get_nodes_from_documents(
                    [Document(text="The library opens at nine. It closes at five.")],
                    show_progress=False,
                )
                self.assertTrue(nodes)
                self.assertEqual(
                    " ".join(node.text for node in nodes),
                    "The library opens at nine. It closes at five.",
                )

                configure_nltk_data_cache(cache)
                self.assertEqual(files[0].stat().st_ino, first_inode)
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

    def test_similarity_gate_abstains_when_evidence_is_below_threshold(self):
        hits = [SimpleNamespace(score=0.19), SimpleNamespace(score=0.08)]
        self.assertEqual(qualifying_sources(hits, DEFAULT_MIN_SCORE), [])
        self.assertEqual(qualifying_sources(hits, 0.1), hits[:1])

if __name__ == "__main__":
    unittest.main()
