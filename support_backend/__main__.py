"""Module CLI entrypoint (`python -m support_backend ...`) without runpy import warnings."""

from __future__ import annotations

import argparse
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import sys

from .db import SupportStore
from .eval_export import main as export_eval_candidates_main
from .eval_runner import (
    format_scorecard_markdown,
    load_env_map,
    run_e2e_eval,
    run_retrieval_eval,
    write_eval_report,
)
from .eval_schema import load_eval_cases, run_deterministic_eval
from .knowledge import main as knowledge_main
from .learned_rules import export_learned_rules
from .llm_client import UnifiedModelRouter
from .model_config import ModelRegistry
from .obsidian_cleaner import main as obsidian_cleaner_main
from .presets import export_dynamic_presets
from .rag_pipeline import export_dynamic_corpus


def _export_corpus_cli(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="python -m support_backend export-corpus")
    parser.add_argument(
        "--from",
        dest="dynamic_dir",
        default="/var/lib/private/wechat-relay/corpus",
        help="Runtime dynamic corpus overlay directory",
    )
    parser.add_argument(
        "--to",
        dest="target_dir",
        default="rag-poc/corpus",
        help="Target Git corpus directory",
    )
    args = parser.parse_args(argv)
    written = export_dynamic_corpus(Path(args.dynamic_dir), Path(args.target_dir))
    print(f"Exported {len(written)} corpus file(s) to {args.target_dir}")
    for path in written:
        print(f"  - {path}")
    return 0


def _export_presets_cli(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(prog="python -m support_backend export-presets")
    parser.add_argument(
        "--from",
        dest="dynamic_dir",
        default="/var/lib/private/wechat-relay/presets",
        help="Runtime dynamic presets directory",
    )
    parser.add_argument(
        "--to",
        dest="target_dir",
        default="rag-poc/corpus",
        help="Target Git corpus directory",
    )
    args = parser.parse_args(argv)
    written = export_dynamic_presets(Path(args.dynamic_dir), Path(args.target_dir))
    print(f"Exported {len(written)} preset file(s) to {args.target_dir}")
    for path in written:
        print(f"  - {path}")
    return 0


def _export_learned_rules_cli(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m support_backend export-learned-rules",
        description="Write back active learned routing rules into 1.*.md preset aliases and lexicon JSON.",
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=Path("/var/lib/private/wechat-relay/library-support.db"),
        help="Support SQLite database path",
    )
    parser.add_argument(
        "--static-corpus",
        type=Path,
        default=Path("rag-poc/corpus"),
        help="Static corpus directory containing baseline 1.*.md files",
    )
    parser.add_argument(
        "--dynamic-presets",
        type=Path,
        default=None,
        help="Optional runtime dynamic presets overlay directory",
    )
    parser.add_argument(
        "--to-presets",
        type=Path,
        default=Path("rag-poc/corpus"),
        help="Target directory to write merged 1.*.md preset files",
    )
    parser.add_argument(
        "--lexicon-out",
        type=Path,
        default=Path("data/learned-lexicon.json"),
        help="Output JSON path for non-preset and regex learned rules",
    )
    parser.add_argument(
        "--min-hits",
        type=int,
        default=0,
        help="Only export active rules with at least this many runtime hits",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview writeback changes without modifying any files",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print machine-readable JSON summary",
    )
    args = parser.parse_args(argv)
    if not args.db.is_file():
        print(f"Database not found: {args.db}", file=sys.stderr)
        return 1

    store = SupportStore(args.db)
    try:
        active_rules = store.list_active_learned_rules()
    finally:
        store.close()

    report = export_learned_rules(
        active_rules=active_rules,
        static_corpus_dir=args.static_corpus,
        dynamic_presets_dir=args.dynamic_presets,
        target_presets_dir=args.to_presets,
        lexicon_out_path=args.lexicon_out,
        min_hits=args.min_hits,
        dry_run=args.dry_run,
    )
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        mode_tag = "[DRY-RUN] " if args.dry_run else ""
        print(
            f"{mode_tag}Considered {report['total_active_considered']} active learned rule(s): "
            f"{len(report['updated_presets'])} preset(s) updated, "
            f"{report['lexicon_rules_count']} lexicon rule(s) exported."
        )
        for item in report["updated_presets"]:
            print(f"  - {item['preset_id']} (+{len(item['added_aliases'])}): {', '.join(item['added_aliases'])}")
        if report["lexicon_out_path"]:
            print(f"  - lexicon: {report['lexicon_out_path']}")
    return 0


def _eval_cli(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m support_backend eval",
        description="Run Step 6 layered evaluation (deterministic / retrieval / e2e).",
    )
    parser.add_argument(
        "--cases",
        type=Path,
        default=Path("data/eval/eval_cases.v1.jsonl"),
        help="Path to versioned JSONL benchmark file",
    )
    parser.add_argument(
        "--layer",
        choices=("deterministic", "retrieval", "e2e"),
        default="deterministic",
        help="Evaluation layer to run (default: deterministic)",
    )
    parser.add_argument(
        "--split",
        choices=("all", "dev", "holdout"),
        default="all",
        help="Dataset split filter (default: all)",
    )
    parser.add_argument(
        "--corpus",
        type=Path,
        default=Path("rag-poc/corpus"),
        help="Static corpus directory containing 0.* and 1.* files",
    )
    parser.add_argument(
        "--dynamic-presets",
        type=Path,
        default=None,
        help="Optional runtime dynamic presets directory",
    )
    parser.add_argument(
        "--index-dir",
        type=Path,
        default=Path("rag-poc/index_v2"),
        help="Tier 2 vector index directory",
    )
    parser.add_argument(
        "--env-file",
        type=Path,
        default=None,
        help="Optional .env file for retrieval/e2e model credentials",
    )
    parser.add_argument(
        "--models-config",
        type=Path,
        default=None,
        help="Optional models.json path for UnifiedModelRouter in retrieval/e2e layers",
    )
    parser.add_argument(
        "--top-k",
        type=int,
        default=4,
        help="Top-K chunks for retrieval evaluation (default: 4)",
    )
    parser.add_argument(
        "--min-score",
        type=float,
        default=0.2,
        help="Minimum similarity score for retrieval hits (default: 0.2)",
    )
    parser.add_argument(
        "--concurrency",
        type=int,
        default=1,
        help="Bounded concurrency for e2e evaluation (default: 1)",
    )
    parser.add_argument(
        "--retry-errors",
        type=int,
        default=0,
        help="Retries with backoff for infra_error cases in retrieval/e2e layer (default: 0)",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=0.0,
        help="Optional pacing delay in seconds between cases in retrieval/e2e layer (default: 0.0)",
    )
    parser.add_argument(
        "--judge",
        action="store_true",
        help="Enable optional LLM semantic verification on e2e answer cases",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=None,
        help="Optional JSON report output path (auto-saves under data/eval/reports/ if omitted for retrieval/e2e)",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Print raw JSON report instead of Markdown scorecard",
    )
    args = parser.parse_args(argv)
    if args.top_k <= 0:
        parser.error("--top-k must be greater than 0")
    if not math.isfinite(args.min_score) or not (0.0 <= args.min_score <= 1.0):
        parser.error("--min-score must be between 0 and 1")
    if not math.isfinite(args.delay) or args.delay < 0.0:
        parser.error("--delay must be a finite number >= 0")
    if args.concurrency <= 0:
        parser.error("--concurrency must be greater than 0")
    if args.retry_errors < 0:
        parser.error("--retry-errors must be >= 0")
    if args.models_config is not None and not args.models_config.is_file():
        parser.error(f"--models-config file not found: {args.models_config}")
    cases = load_eval_cases(args.cases, split=args.split)

    def _cli_progress(prog: dict[str, object]) -> None:
        comp = int(prog.get("completed") or 0)
        tot = int(prog.get("total") or 0)
        if comp == 0:
            print(f"[eval {args.layer}] starting {tot} case(s)...", file=sys.stderr, flush=True)
            return
        pct = (comp / tot * 100.0) if tot > 0 else 0.0
        cid = prog.get("current_case_id") or ""
        st = prog.get("last_status") or ""
        stage = prog.get("last_stage_path") or ""
        ms = prog.get("last_duration_ms")
        ms_s = f"{ms:.0f}ms" if isinstance(ms, (int, float)) else "-"
        el = prog.get("elapsed_seconds") or 0.0
        print(
            f"[{comp}/{tot} {pct:5.1f}%] {cid} {st} ({stage}, {ms_s}) elapsed={el}s",
            file=sys.stderr,
            flush=True,
        )

    if args.layer == "deterministic":
        summary = run_deterministic_eval(
            cases,
            corpus_dir=args.corpus,
            dynamic_presets_dir=args.dynamic_presets,
        )
        report = summary.to_dict()
        report["split"] = args.split
    elif args.layer == "retrieval":
        env_map = load_env_map(args.env_file)
        model_router = (
            UnifiedModelRouter(ModelRegistry(args.models_config, env=env_map))
            if args.models_config is not None
            else None
        )
        report = run_retrieval_eval(
            cases,
            index_dir=args.index_dir,
            env=env_map,
            top_k=args.top_k,
            min_score=args.min_score,
            retry_errors=args.retry_errors,
            request_delay_seconds=args.delay,
            model_router=model_router,
            on_progress=_cli_progress,
        )
        report["split"] = args.split
    else:
        env_map = load_env_map(args.env_file)
        model_router = (
            UnifiedModelRouter(ModelRegistry(args.models_config, env=env_map))
            if args.models_config is not None
            else None
        )
        report = run_e2e_eval(
            cases,
            corpus_dir=args.corpus,
            index_dir=args.index_dir,
            env=env_map,
            dynamic_presets_dir=args.dynamic_presets,
            concurrency=args.concurrency,
            retry_errors=args.retry_errors,
            request_delay_seconds=args.delay,
            use_judge=bool(args.judge),
            model_router=model_router,
            on_progress=_cli_progress,
        )
        report["split"] = args.split

    out_path = args.out
    if out_path is None and args.layer in {"retrieval", "e2e"}:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        out_path = Path("data/eval/reports") / f"{stamp}-{args.split}-{args.layer}.json"
    if out_path is not None:
        write_eval_report(report, out_path)

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(format_scorecard_markdown(report))
        if out_path is not None:
            print(f"\nReport saved: {out_path}")

    return 0 if report.get("passed") else 1


_TOP_LEVEL_HELP = """usage: python -m support_backend <command> [options]

Support backend CLI tools.

commands:
  inspect-chunks         Preview 0.*-only corpus chunks and citation metadata
  build-index            Build Tier 2 0.*-only vector index
  eval                   Run Step 6 layered evaluation (deterministic / retrieval / e2e)
  export-corpus          Export runtime dynamic corpus overlay files to Git corpus directory
  export-presets         Export runtime dynamic presets to Git corpus directory
  export-learned-rules   Write back active learned routing rules to 1.*.md aliases & lexicon JSON
  clean-obsidian         Clean Obsidian clipper markdown files into corpus format
  export-eval-candidates Export evaluation candidate cases from the support database

Run `python -m support_backend <command> --help` for command-specific options.
"""


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args:
        print(_TOP_LEVEL_HELP, file=sys.stderr, end="")
        return 2
    if args[0] in {"-h", "--help"}:
        print(_TOP_LEVEL_HELP, end="")
        return 0
    if args[0] == "export-presets":
        return _export_presets_cli(args[1:])
    if args[0] == "export-learned-rules":
        return _export_learned_rules_cli(args[1:])
    if args[0] == "export-corpus":
        return _export_corpus_cli(args[1:])
    if args[0] == "clean-obsidian":
        return obsidian_cleaner_main(args[1:])
    if args[0] == "eval":
        return _eval_cli(args[1:])
    if args[0] == "export-eval-candidates":
        return export_eval_candidates_main(args[1:])
    return knowledge_main(args)


if __name__ == "__main__":
    raise SystemExit(main())
