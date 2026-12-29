"""Command-line tools for Tier 2 corpus inspection and indexing."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Sequence

from .assets_migration import resolve_active_corpus_dirs
from .knowledge_corpus import build_chunks_from_corpus
from .knowledge_index import build_tier2_index
from .llm_client import UnifiedModelRouter
from .model_config import ModelRegistry
from .shared import load_env_map

def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="support-knowledge", description="Tier 2 0.-only corpus tools")
    sub = parser.add_subparsers(dest="cmd", required=True)

    inspect_p = sub.add_parser("inspect-chunks", help="Preview 0.-only chunks and citation metadata without API calls")
    inspect_p.add_argument("--corpus", type=Path, default=Path("rag-poc/corpus"))

    build_p = sub.add_parser("build-index", help="Build Tier 2 0.-only vector index")
    build_p.add_argument(
        "--corpus", type=Path, help="Static corpus directory (default: SUPPORT_CORPUS_DIR or rag-poc/corpus)"
    )
    build_p.add_argument(
        "--dynamic-corpus",
        type=Path,
        help="Runtime corpus directory (default: SUPPORT_DYNAMIC_CORPUS_DIR or corpus beside the configured DB/log)",
    )
    build_p.add_argument("--index-dir", type=Path, default=Path("rag-poc/index_v2"))
    build_p.add_argument("--env-file", type=Path, help="Optional .env file for model and corpus settings")
    build_p.add_argument(
        "--models-config",
        type=Path,
        default=None,
        help="Optional models.json path for UnifiedModelRouter (preferred over --env-file; auto-uses SUPPORT_MODELS_CONFIG_PATH when neither is set)",
    )

    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.cmd == "inspect-chunks":
        chunks = build_chunks_from_corpus(args.corpus)
        by_file: dict[str, int] = {}
        missing_source: list[str] = []
        for c in chunks:
            by_file[c.file_name] = by_file.get(c.file_name, 0) + 1
            if not c.source_url:
                missing_source.append(c.file_name)
        print(
            json.dumps(
                {
                    "chunk_count": len(chunks),
                    "files": by_file,
                    "missing_source_files": sorted(set(missing_source)),
                    "sample": [
                        {
                            "file_name": c.file_name,
                            "source_url": c.source_url,
                            "header_path": c.header_path,
                            "section_title": c.section_title,
                            "chars": len(c.text),
                        }
                        for c in chunks[:8]
                    ],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return 0

    if args.cmd == "build-index":
        if args.models_config is not None and not args.models_config.is_file():
            parser.error(f"--models-config file not found: {args.models_config}")
        if args.env_file is not None and not args.env_file.is_file():
            parser.error(f"--env-file not found: {args.env_file}")
        env_map = load_env_map(args.env_file)
        models_cfg_path: Path | None = args.models_config
        if models_cfg_path is None and args.env_file is None:
            env_models_raw = str(env_map.get("SUPPORT_MODELS_CONFIG_PATH") or "").strip()
            if env_models_raw and Path(env_models_raw).is_file():
                models_cfg_path = Path(env_models_raw)
        model_router = (
            UnifiedModelRouter(ModelRegistry(models_cfg_path, env=env_map))
            if models_cfg_path is not None
            else None
        )
        corpus_dir = args.corpus or Path(env_map.get("SUPPORT_CORPUS_DIR", "").strip() or "rag-poc/corpus")
        dynamic_corpus_dir = args.dynamic_corpus
        if dynamic_corpus_dir is None:
            dynamic_raw = env_map.get("SUPPORT_DYNAMIC_CORPUS_DIR", "").strip()
            runtime_file = env_map.get("SUPPORT_DB_PATH", "").strip() or env_map.get("RELAY_LOG_PATH", "").strip()
            if dynamic_raw:
                dynamic_corpus_dir = Path(dynamic_raw)
            elif runtime_file:
                dynamic_corpus_dir = Path(runtime_file).parent / "corpus"
        corpus_dir, dynamic_corpus_dir = resolve_active_corpus_dirs(corpus_dir, dynamic_corpus_dir)
        files_n, chunks_n = build_tier2_index(
            corpus_dir=corpus_dir,
            index_dir=args.index_dir,
            dynamic_corpus_dir=dynamic_corpus_dir,
            env=env_map,
            model_router=model_router,
        )
        for item in Path(args.index_dir).rglob("*"):
            if item.is_file():
                item.chmod(0o644)
            elif item.is_dir():
                item.chmod(0o755)
        Path(args.index_dir).chmod(0o755)
        print(f"Built Tier 2 index: files={files_n} chunks={chunks_n} dir={args.index_dir}")
        return 0
    return 1
