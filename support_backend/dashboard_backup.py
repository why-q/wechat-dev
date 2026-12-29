"""Build history archives and validate uploaded backups before restore."""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from contextlib import AbstractContextManager, nullcontext
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path, PurePosixPath
import stat
import tempfile
from typing import Any
import zipfile

from .asset_restore import (
    MAX_SEED_STATE_BYTES,
    is_backup_asset_file as _is_backup_asset_file,
    matches_asset_pattern,
    prepare_seed_targets,
)
from .assets_migration import (
    ASSET_CATEGORIES,
    EVAL_CASES_FILENAME,
    SEED_STATE_FILENAME,
    resolve_active_corpus_dirs,
    resolve_active_eval_cases_path,
    resolve_active_presets_dirs,
)
from .dashboard_rag import MAX_UPLOAD_FILE_BYTES, _FILE_PARSE_ERRORS, _ZipDirectoryTooLarge, _preflight_zip_directory
from .db import SupportStore
from .eval_schema import (
    VALID_ABSTAIN_REASONS,
    VALID_ACTIONS,
    VALID_CATEGORIES,
    VALID_SPLITS,
    parse_eval_cases_jsonl,
)
from .eval_workspace import eval_case_bank_lock, eval_seed_cases_path
from .filter_rules import validate_filter_rule_markdown
from .media import (
    MAX_IMAGE_BYTES,
    MediaValidationError,
    is_safe_storage_name,
    validate_image_bytes,
)
from .monitor import MAX_BACKUP_RELAY_BYTES, MAX_BACKUP_SQLITE_BYTES
from .policies import validate_policy_markdown
from .presets import PresetCatalog, PresetConflictError, _preset_document, split_frontmatter
from .prompts import BASE_CONTEXT_FILENAME, MAX_PROMPT_BODY_CHARS, validate_prompt_markdown
from .rag_pipeline_support import _lock_corpus_writes
from .schema import SCHEMA_VERSION
from .templates import validate_template_markdown

MAX_BACKUP_UPLOAD_BYTES = 64 * 1024 * 1024
_MAX_BACKUP_MEDIA_TOTAL_BYTES = MAX_BACKUP_UPLOAD_BYTES
_MAX_BACKUP_ASSETS_TOTAL_BYTES = 16 * 1024 * 1024
_MAX_BACKUP_ASSET_FILES = 10_000
_MAX_BACKUP_ZIP_DIRECTORY_BYTES = 8 * 1024 * 1024
_MAX_BACKUP_ZIP_ENTRIES = 65_536
_BACKUP_MULTIPART_HEADROOM_BYTES = 16 * 1024
_BACKUP_ZIP_MANIFEST_RESERVE_BYTES = 4 * 1024
_SQLITE_MAGIC = b"SQLite format 3\x00"
_UTC8 = timezone(timedelta(hours=8))


class InvalidBackupAsset(ValueError):
    """Keep filenames out of the restore log and parser details out of the response."""

    def __init__(self, relative_path: str) -> None:
        super().__init__("invalid_backup_assets")
        self.relative_path = relative_path


def _backup_asset_dir(asset_dirs: Mapping[str, Path | None], category: str) -> Path | None:
    directory = asset_dirs.get(category)
    if directory is not None and directory.is_symlink():
        raise ValueError("unsafe_backup_asset")
    return directory


def _collect_backup_asset_entries(
    asset_dirs: Mapping[str, Path | None],
) -> tuple[dict[str, Path], list[str]]:
    """Resolve active assets, distinguishing an empty category from one not backed up."""
    entries: dict[str, Path] = {}
    empty_categories: list[str] = []
    static = asset_dirs.get("static_corpus")
    dynamic = asset_dirs.get("corpus")
    root = asset_dirs.get("runtime_root")
    state = root / SEED_STATE_FILENAME if root is not None else None
    if state is not None and state.is_symlink():
        raise ValueError("unsafe_backup_asset")

    def add_entry(name: str, path: Path) -> None:
        if name not in entries and len(entries) >= _MAX_BACKUP_ASSET_FILES:
            raise ValueError("backup_too_large")
        entries[name] = path

    for cat in ASSET_CATEGORIES:
        directory = _backup_asset_dir(asset_dirs, cat)
        try:
            if cat == "eval":
                if directory is None:
                    continue
                seed = asset_dirs.get("static_eval") or eval_seed_cases_path()
                path = resolve_active_eval_cases_path(seed, directory)
            elif cat == "corpus" and static is not None:
                sources = resolve_active_corpus_dirs(static, dynamic)
            elif cat == "presets":
                sources = resolve_active_presets_dirs(asset_dirs.get("static_presets") or static, directory)
            else:
                sources = (directory, None)
        except (ValueError, RecursionError) as exc:
            # Resolving active sources can read the marker before it is snapshotted.
            raise InvalidBackupAsset(SEED_STATE_FILENAME) from exc
        if cat == "eval":
            if path.is_symlink():
                raise ValueError("unsafe_backup_asset")
            if path.is_file():
                add_entry(f"eval/{EVAL_CASES_FILENAME}", path)
            continue
        before = len(entries)
        for source in sources:
            if source is None or not source.is_dir():
                continue
            for path in source.iterdir():
                if _is_backup_asset_file(cat, path.name) and not path.is_symlink():
                    if path.is_file():
                        add_entry(f"{cat}/{path.name}", path)
                elif matches_asset_pattern(cat, path.name):
                    raise ValueError("unsafe_backup_asset")
        if len(entries) == before and directory is not None and directory.is_dir():
            empty_categories.append(cat)
    if state is not None and state.is_file():
        add_entry(SEED_STATE_FILENAME, state)
    return entries, empty_categories


def relay_history_guard(relay_store: object | None) -> AbstractContextManager[Any]:
    guard = getattr(relay_store, "history_guard", None)
    return guard() if callable(guard) else nullcontext()


def build_history_backup_zip(
    store: SupportStore,
    *,
    relay_store: object | None,
    operator: str,
    now_epoch: float,
    include_media: bool = False,
    include_assets: bool = False,
    asset_dirs: Mapping[str, Path | None] | None = None,
    asset_stats: dict[str, int] | None = None,
) -> tuple[bytes, dict[str, int], bool, int, int]:
    dt_utc8 = datetime.fromtimestamp(float(now_epoch), tz=_UTC8)
    dt_utc = datetime.fromtimestamp(float(now_epoch), tz=timezone.utc)

    max_zip_bytes = max(0, MAX_BACKUP_UPLOAD_BYTES - _BACKUP_MULTIPART_HEADROOM_BYTES)
    media_count = 0
    media_bytes_total = 0
    media_omitted_count = 0
    asset_snapshot: dict[str, bytes] = {}
    asset_bytes_total = 0
    empty_categories: list[str] = []

    with tempfile.TemporaryDirectory(prefix="wechat-support-backup-") as tmpdir:
        tmp_root = Path(tmpdir)
        sqlite_path = tmp_root / "support.sqlite"
        relay_bytes: bytes | None = None
        with relay_history_guard(relay_store):
            snapshot_fn = getattr(relay_store, "snapshot_bytes", None)
            if callable(snapshot_fn):
                relay_bytes = snapshot_fn(max_bytes=MAX_BACKUP_RELAY_BYTES)
            with store._lock:
                counts = store.export_download_history(sqlite_path, max_bytes=MAX_BACKUP_SQLITE_BYTES)
                media_epoch = store.maintenance_epoch
                media_names = store.list_retained_media_storage_names() if include_media else ()
            # Pin the bounded asset contents before a restore can replace them during compression.
            if include_assets and asset_dirs:
                eval_dir = _backup_asset_dir(asset_dirs, "eval")
                eval_guard = eval_case_bank_lock(eval_dir) if eval_dir is not None else nullcontext()
                corpus_dir = _backup_asset_dir(asset_dirs, "corpus")
                corpus_guard = _lock_corpus_writes(corpus_dir) if corpus_dir is not None else nullcontext()
                with eval_guard, corpus_guard:
                    asset_entries, empty_categories = _collect_backup_asset_entries(asset_dirs)
                    for rel_key, path in asset_entries.items():
                        limit = MAX_SEED_STATE_BYTES if path.name == SEED_STATE_FILENAME else MAX_UPLOAD_FILE_BYTES
                        limit = min(limit, _MAX_BACKUP_ASSETS_TOTAL_BYTES - asset_bytes_total)
                        try:
                            with path.open("rb") as source:
                                raw_asset = source.read(limit + 1)
                        except OSError as exc:
                            raise InvalidBackupAsset(rel_key) from exc
                        if len(raw_asset) > limit:
                            raise ValueError("backup_too_large")
                        asset_snapshot[rel_key] = raw_asset
                        asset_bytes_total += len(raw_asset)
        asset_count = len(asset_snapshot)
        includes_assets = bool(asset_count or empty_categories)
        if includes_assets:
            assert asset_dirs is not None
            _validate_export_snapshot(asset_snapshot, empty_categories, asset_bytes_total, asset_dirs)
        if sqlite_path.stat().st_size > MAX_BACKUP_SQLITE_BYTES:
            raise ValueError("backup_too_large")
        includes_relay = relay_bytes is not None
        # Every backup includes the SQLite database and the manifest.
        fixed_entries = 2 + asset_count + int(includes_relay)
        if fixed_entries > _MAX_BACKUP_ZIP_ENTRIES:
            raise ValueError("backup_too_large")
        relay_log_bytes = len(relay_bytes) if relay_bytes is not None else 0
        zip_path = tmp_root / "backup.zip"
        with zipfile.ZipFile(zip_path, mode="w", compression=zipfile.ZIP_DEFLATED) as zf:
            zf.write(sqlite_path, arcname="support.sqlite")
            try:
                sqlite_path.unlink(missing_ok=True)
            except OSError:
                pass
            if relay_bytes is not None:
                zf.writestr("relay-events.jsonl", relay_bytes)
                relay_bytes = None

            for rel_key, raw_asset in asset_snapshot.items():
                zf.writestr(f"assets/{rel_key}", raw_asset)
            asset_snapshot.clear()

            if include_media:
                media_store = getattr(store, "media_store", None)
                if media_store is not None and hasattr(media_store, "read_bytes"):
                    central_dir_bytes = 22 + sum(
                        46 + len(info.filename.encode("utf-8")) + len(info.extra) + len(info.comment)
                        for info in zf.infolist()
                    )
                    for storage_name in media_names:
                        if not is_safe_storage_name(storage_name):
                            continue
                        arcname = f"media/{storage_name}"
                        arcname_len = len(arcname.encode("utf-8"))
                        current_written = zf.fp.tell() if zf.fp is not None else 0
                        base_zip_bytes = (
                            current_written
                            + central_dir_bytes
                            + _BACKUP_ZIP_MANIFEST_RESERVE_BYTES
                            + 76
                            + 2 * arcname_len
                        )
                        remaining_zip_budget = max_zip_bytes - base_zip_bytes
                        remaining_media_budget = _MAX_BACKUP_MEDIA_TOTAL_BYTES - media_bytes_total
                        if remaining_zip_budget <= 0 or remaining_media_budget <= 0:
                            break
                        # A later restore may reuse storage names for different images.
                        with store._lock:
                            if store.maintenance_epoch != media_epoch:
                                break
                            raw = media_store.read_bytes(storage_name, retained_names=(storage_name,))
                        if raw is None or len(raw) > min(remaining_zip_budget, remaining_media_budget):
                            continue
                        if fixed_entries + media_count >= _MAX_BACKUP_ZIP_ENTRIES:
                            raise ValueError("backup_too_large")
                        zf.writestr(
                            arcname,
                            raw,
                            compress_type=zipfile.ZIP_STORED,
                        )
                        central_dir_bytes += 46 + arcname_len
                        media_count += 1
                        media_bytes_total += len(raw)
                media_omitted_count = len(media_names) - media_count

            manifest = {
                "exported_at_utc8": dt_utc8.strftime("%Y-%m-%d %H:%M:%S+08:00"),
                "exported_at_utc": dt_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "operator": operator,
                "schema_version": SCHEMA_VERSION,
                "history_table_counts": counts,
                "history_total_rows": sum(counts.values()),
                "includes_relay_log": includes_relay,
                "relay_log_bytes": relay_log_bytes,
                "includes_media": bool(include_media and media_count > 0),
                "media_file_count": media_count,
                "media_total_bytes": media_bytes_total,
                "media_truncated": bool(media_omitted_count > 0),
                "media_omitted_count": media_omitted_count,
                "includes_assets": includes_assets,
                "asset_file_count": asset_count,
                "asset_total_bytes": asset_bytes_total,
                "empty_asset_categories": empty_categories,
                "asset_truncated": False,
                "asset_omitted_count": 0,
            }
            zf.writestr(
                "backup-manifest.json",
                json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8"),
            )
        if zip_path.stat().st_size > max_zip_bytes:
            raise ValueError("backup_too_large")
        zip_bytes = zip_path.read_bytes()
    if asset_stats is not None:
        asset_stats["includes_assets"] = includes_assets
        asset_stats["asset_file_count"] = asset_count
        asset_stats["asset_total_bytes"] = asset_bytes_total
    return zip_bytes, counts, includes_relay, media_count, media_omitted_count


def _read_zip_member_bounded(zf: zipfile.ZipFile, info: zipfile.ZipInfo, *, max_bytes: int) -> bytes:
    if info.file_size > max_bytes:
        raise ValueError("backup_too_large")
    out = bytearray()
    with zf.open(info, "r") as handle:
        while True:
            chunk = handle.read(65536)
            if not chunk:
                break
            if len(out) + len(chunk) > max_bytes:
                raise ValueError("backup_too_large")
            out.extend(chunk)
    return bytes(out)


def _validate_relay_jsonl_bytes(raw_bytes: bytes) -> None:
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError("invalid_relay_log_encoding") from exc
    for line in text.split("\n"):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            obj = json.loads(stripped)
        except ValueError as exc:
            raise ValueError("invalid_relay_log_json") from exc
        if not isinstance(obj, dict):
            raise ValueError("invalid_relay_log_json")


_BACKUP_ASSET_CATEGORIES = frozenset(ASSET_CATEGORIES)


def _unique_manifest_fields(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    fields = dict(pairs)
    if len(fields) != len(pairs):
        raise ValueError("invalid_backup_assets")
    return fields


def _validate_asset_manifest(raw: bytes, assets: Mapping[str, zipfile.ZipInfo]) -> set[str]:
    try:
        manifest = json.loads(raw, object_pairs_hook=_unique_manifest_fields)
    except (ValueError, RecursionError) as exc:
        raise ValueError("invalid_backup_assets") from exc
    if not isinstance(manifest, dict):
        raise ValueError("invalid_backup_assets")

    empty = manifest.get("empty_asset_categories")
    if not isinstance(empty, list) or any(cat not in ASSET_CATEGORIES or cat == "eval" for cat in empty):
        raise ValueError("invalid_backup_assets")
    empty_categories = set(empty)
    if len(empty_categories) != len(empty) or (
        empty_categories and any(key.partition("/")[0] in empty_categories for key in assets)
    ):
        raise ValueError("invalid_backup_assets")

    for field, expected in (
        ("includes_assets", bool(assets or empty_categories)),
        ("asset_file_count", len(assets)),
        ("asset_total_bytes", sum(info.file_size for info in assets.values())),
        ("asset_truncated", False),
        ("asset_omitted_count", 0),
    ):
        value = manifest.get(field)
        # JSON booleans must not stand in for integer counts, or vice versa.
        if type(value) is not type(expected) or value != expected:
            raise ValueError("incomplete_backup_assets")
    return empty_categories


def extract_backup_upload(
    filename: str,
    payload: bytes,
    tmpdir: Path,
    *,
    extracted_assets: dict[str, bytes] | None = None,
    empty_categories: set[str] | None = None,
) -> tuple[Path, bytes | None, dict[str, bytes]]:
    """Validate and unpack an uploaded backup ZIP or standalone SQLite file into `tmpdir`."""
    if not payload:
        raise ValueError("empty_backup_upload")
    sqlite_dest = tmpdir / "support.sqlite"
    lower_name = (filename or "").strip().lower()
    is_zip = payload.startswith(b"PK\x03\x04") or lower_name.endswith(".zip")
    if is_zip:
        try:
            stream = _preflight_zip_directory(
                payload,
                max_directory_bytes=_MAX_BACKUP_ZIP_DIRECTORY_BYTES,
                max_entries=_MAX_BACKUP_ZIP_ENTRIES,
            )
            zf = zipfile.ZipFile(stream, "r")
        except _ZipDirectoryTooLarge as exc:
            raise ValueError("backup_too_large") from exc
        except zipfile.BadZipFile as exc:
            raise ValueError("invalid_zip_archive") from exc
        with zf:
            all_infos = zf.infolist()
            for info in all_infos:
                name = info.filename
                if (
                    name.startswith("/")
                    or name.startswith("\\")
                    or "\\" in name
                    or ".." in PurePosixPath(name).parts
                ):
                    raise ValueError("unsafe_zip_path")
                if stat.S_ISLNK(info.external_attr >> 16):
                    raise ValueError("unsafe_zip_symlink")
            infos = [info for info in all_infos if not info.is_dir()]
            sqlite_info: zipfile.ZipInfo | None = None
            relay_info: zipfile.ZipInfo | None = None
            manifest_info: zipfile.ZipInfo | None = None
            flat_sqlites: list[zipfile.ZipInfo] = []
            media_infos: dict[str, zipfile.ZipInfo] = {}
            asset_infos: dict[str, zipfile.ZipInfo] = {}
            for info in infos:
                name = info.filename
                if name == "support.sqlite":
                    if sqlite_info is not None:
                        raise ValueError("duplicate_backup_sqlite")
                    sqlite_info = info
                elif name == "relay-events.jsonl":
                    if relay_info is not None:
                        raise ValueError("duplicate_relay_log")
                    relay_info = info
                elif name == "backup-manifest.json" and extracted_assets is not None:
                    if manifest_info is not None:
                        raise ValueError("invalid_backup_assets")
                    manifest_info = info
                elif name.startswith("media/"):
                    parts = PurePosixPath(name).parts
                    if len(parts) != 2 or parts[0] != "media" or not is_safe_storage_name(parts[1]):
                        raise ValueError("unsafe_media_zip_path")
                    if parts[1] in media_infos:
                        raise ValueError("duplicate_media_zip_entry")
                    media_infos[parts[1]] = info
                elif name.startswith("assets/") and extracted_assets is not None:
                    parts = PurePosixPath(name).parts
                    if len(parts) == 2 and parts[0] == "assets" and parts[1] == SEED_STATE_FILENAME:
                        rel_key = SEED_STATE_FILENAME
                    elif (
                        len(parts) == 3
                        and parts[0] == "assets"
                        and parts[1] in _BACKUP_ASSET_CATEGORIES
                        and _is_backup_asset_file(parts[1], parts[2])
                    ):
                        cat, leaf = parts[1], parts[2]
                        rel_key = f"{cat}/{leaf}"
                    else:
                        raise ValueError("unsafe_assets_zip_path")
                    if rel_key in asset_infos:
                        raise ValueError("duplicate_assets_zip_entry")
                    if len(asset_infos) >= _MAX_BACKUP_ASSET_FILES:
                        raise ValueError("backup_too_large")
                    asset_infos[rel_key] = info
                elif "/" not in name and "\\" not in name and name.lower().endswith((".sqlite", ".db")):
                    flat_sqlites.append(info)
            if sqlite_info is None:
                if len(flat_sqlites) == 1:
                    sqlite_info = flat_sqlites[0]
                else:
                    raise ValueError("missing_backup_sqlite")
            if manifest_info is not None:
                raw_manifest = _read_zip_member_bounded(zf, manifest_info, max_bytes=64 * 1024)
                empty = _validate_asset_manifest(raw_manifest, asset_infos)
                if empty_categories is not None:
                    empty_categories.update(empty)
            elif asset_infos:
                raise ValueError("incomplete_backup_assets")
            sqlite_bytes = _read_zip_member_bounded(zf, sqlite_info, max_bytes=MAX_BACKUP_SQLITE_BYTES)
            if not sqlite_bytes.startswith(_SQLITE_MAGIC):
                raise ValueError("invalid_sqlite_header")
            relay_bytes: bytes | None = None
            if relay_info is not None:
                relay_bytes = _read_zip_member_bounded(zf, relay_info, max_bytes=MAX_BACKUP_RELAY_BYTES)
                _validate_relay_jsonl_bytes(relay_bytes)
            media_files: dict[str, bytes] = {}
            media_total_bytes = 0
            for storage_name, minfo in media_infos.items():
                remaining_budget = _MAX_BACKUP_MEDIA_TOTAL_BYTES - media_total_bytes
                if remaining_budget <= 0:
                    raise ValueError("backup_too_large")
                per_file_cap = min(MAX_IMAGE_BYTES, remaining_budget)
                raw = _read_zip_member_bounded(zf, minfo, max_bytes=per_file_cap)
                try:
                    _mime_type, ext = validate_image_bytes(raw, max_bytes=MAX_IMAGE_BYTES)
                except MediaValidationError as exc:
                    if str(exc) == "image_too_large":
                        raise ValueError("backup_too_large") from exc
                    raise ValueError("invalid_backup_media") from exc
                if PurePosixPath(storage_name).suffix.lower() != ext:
                    raise ValueError("invalid_backup_media_ext")
                media_files[storage_name] = raw
                media_total_bytes += len(raw)

            assets_total_bytes = 0
            for rel_key, ainfo in asset_infos.items():
                remaining_asset_budget = _MAX_BACKUP_ASSETS_TOTAL_BYTES - assets_total_bytes
                max_entry = MAX_SEED_STATE_BYTES if rel_key == SEED_STATE_FILENAME else MAX_UPLOAD_FILE_BYTES
                per_file_cap = min(max_entry, remaining_asset_budget)
                raw_asset = _read_zip_member_bounded(zf, ainfo, max_bytes=per_file_cap)
                if len(raw_asset) != ainfo.file_size:
                    raise ValueError("invalid_backup_assets")
                if extracted_assets is not None:
                    extracted_assets[rel_key] = raw_asset
                assets_total_bytes += len(raw_asset)

            sqlite_dest.write_bytes(sqlite_bytes)
            os.chmod(sqlite_dest, 0o600)
            return sqlite_dest, relay_bytes, media_files

    if not payload.startswith(_SQLITE_MAGIC):
        raise ValueError("invalid_backup_format")
    if len(payload) > MAX_BACKUP_SQLITE_BYTES:
        raise ValueError("backup_too_large")
    sqlite_dest.write_bytes(payload)
    os.chmod(sqlite_dest, 0o600)
    return sqlite_dest, None, {}


def _split_backup_markdown(text: str, rel_key: str) -> tuple[dict[str, object], str]:
    # Match Path.read_text() in the loaders without changing the bytes to be published.
    try:
        meta, body = split_frontmatter(text.replace("\r\n", "\n").replace("\r", "\n"))
    except (*_FILE_PARSE_ERRORS, RecursionError) as exc:
        raise InvalidBackupAsset(rel_key) from exc
    if not body:
        raise InvalidBackupAsset(rel_key)
    return meta, body


def _restored_catalog_files(
    cat: str, files: Mapping[str, str], directory: Path | None,
) -> Iterator[tuple[str, str]]:
    yield from files.items()
    if directory is None or not directory.is_dir():
        return
    if directory.is_symlink():
        raise ValueError("unsafe_assets_zip_path")
    # The loader also sees protected files (e.g. hidden templates) left by a restore.
    remaining = _MAX_BACKUP_ASSETS_TOTAL_BYTES
    for path in directory.glob("1.*.md" if cat == "presets" else "*.md"):
        if not stat.S_ISREG(path.lstat().st_mode):
            raise ValueError("unsafe_assets_zip_path")
        if _is_backup_asset_file(cat, path.name):
            continue
        limit = min(remaining, MAX_UPLOAD_FILE_BYTES)
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, "rb") as source:
            raw = source.read(limit + 1)
        if len(raw) > limit:
            raise ValueError("backup_too_large")
        remaining -= len(raw)
        yield path.name, raw.decode("utf-8")


def _validate_restored_catalog(cat: str, files: Mapping[str, str], directory: Path | None) -> None:
    seen_ids: set[str] = set()
    presets = []
    for leaf, text in _restored_catalog_files(cat, files, directory):
        if cat == "presets":
            meta, body = _split_backup_markdown(text, f"{cat}/{leaf}")
            presets.append(_preset_document(meta, body, Path(leaf), is_dynamic=True))
            continue
        if cat == "templates":
            template = validate_template_markdown(text)
            valid, asset_id = template.ok, template.template_id
        elif cat == "filters":
            rule = validate_filter_rule_markdown(text)
            valid, asset_id = rule.ok, rule.rule_id
        elif cat == "prompts" and leaf == BASE_CONTEXT_FILENAME:
            if not 0 < len(text.lstrip("\ufeff").strip()) <= MAX_PROMPT_BODY_CHARS:
                raise InvalidBackupAsset(f"{cat}/{leaf}")
            continue
        elif cat == "prompts":
            prompt = validate_prompt_markdown(text)
            valid, asset_id = prompt.ok, prompt.prompt_id
        elif cat == "policies":
            policy = validate_policy_markdown(text)
            valid, asset_id = policy.ok, policy.policy_id
        else:
            raise ValueError("invalid_backup_assets")
        if not valid or asset_id in seen_ids:
            raise InvalidBackupAsset(f"{cat}/{leaf}")
        seen_ids.add(asset_id)
    if presets:
        try:
            PresetCatalog(presets)
        except PresetConflictError as exc:
            raise InvalidBackupAsset(f"{cat}/{exc.source_path.name}") from exc


def validate_backup_assets(
    extracted_assets: Mapping[str, bytes],
    *,
    target_dirs: Mapping[str, Path | None],
    empty_categories: set[str],
) -> tuple[dict[str, dict[str, str]], str | None]:
    """Check the final catalogs under the publication locks, before history maintenance."""
    by_category: dict[str, dict[str, str]] = {cat: {} for cat in empty_categories}
    seed_state_text: str | None = None

    for rel_key, raw_bytes in extracted_assets.items():
        if b"\x00" in raw_bytes:
            raise InvalidBackupAsset(rel_key)
        try:
            text = raw_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise InvalidBackupAsset(rel_key) from exc
        if rel_key == SEED_STATE_FILENAME:
            seed_state_text = text
            continue
        if "/" not in rel_key:
            raise ValueError("unsafe_assets_zip_path")
        cat, leaf = rel_key.split("/", 1)
        if cat not in _BACKUP_ASSET_CATEGORIES or not _is_backup_asset_file(cat, leaf):
            raise ValueError("unsafe_assets_zip_path")
        if cat == "corpus":
            _split_backup_markdown(text, rel_key)
        elif cat == "eval":
            try:
                parsed_eval = parse_eval_cases_jsonl(text, split="all")
            except (ValueError, TypeError, RecursionError) as exc:
                raise InvalidBackupAsset(rel_key) from exc
            seen_ids: set[str] = set()
            intent_splits: dict[str, set[str]] = {}
            for item in parsed_eval:
                if (
                    item.case_id in seen_ids
                    or item.split not in VALID_SPLITS
                    or item.category not in VALID_CATEGORIES
                    or item.expected_action not in VALID_ACTIONS
                    or item.abstain_reason not in VALID_ABSTAIN_REASONS
                ):
                    raise InvalidBackupAsset(rel_key)
                seen_ids.add(item.case_id)
                intent_splits.setdefault(item.intent_group, set()).add(item.split)
            if any(len(splits) > 1 for splits in intent_splits.values()):
                raise InvalidBackupAsset(rel_key)
        by_category.setdefault(cat, {})[leaf] = text

    for cat, files in by_category.items():
        if cat not in {"corpus", "eval"}:
            _validate_restored_catalog(cat, files, target_dirs.get(cat))
    return by_category, seed_state_text


def _validate_export_snapshot(
    snapshot: Mapping[str, bytes], empty: list[str], total: int, asset_dirs: Mapping[str, Path | None],
) -> None:
    categories, seed = validate_backup_assets(snapshot, target_dirs={}, empty_categories=set(empty))
    try:
        final_seed = prepare_seed_targets(
            asset_dirs.get("runtime_root"), categories, asset_dirs, local_text=seed, backup_text=None,
        )["root"]
    except (ValueError, OSError) as exc:
        if str(exc) == "backup_too_large":
            raise
        raise InvalidBackupAsset(SEED_STATE_FILENAME) from exc
    final_bytes = total - len(snapshot.get(SEED_STATE_FILENAME, b"")) + len(final_seed.encode("utf-8"))
    if final_bytes > _MAX_BACKUP_ASSETS_TOTAL_BYTES or len(snapshot) + int(seed is None) > _MAX_BACKUP_ASSET_FILES:
        raise ValueError("backup_too_large")
