"""Fault cases for dashboard history restore and staged images."""

import asyncio
from contextlib import closing
import io
import json
import os
from pathlib import Path
import sqlite3
import stat
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from zipfile import ZipFile, ZipInfo

from fastapi import FastAPI

from relay_receiver import RelayEventStore
from support_backend import SupportPipeline, SupportStore
from frontend.dashboard_admin_views import _admin_notice_from_params
from support_backend import dashboard as dashboard_module
from support_backend.asset_restore import recover_asset_restore
from support_backend.dashboard import create_dashboard_router
from support_backend.filters import FilterDecision
from support_backend.presets import render_preset_markdown
from support_backend.templates import render_template_markdown
from tests.test_dashboard import _ASGIClient, _basic_auth


_PNG = b"\x89PNG\r\n\x1a\n"
_LIVE_NAME = "a" * 32 + ".png"
_SECOND_NAME = "b" * 32 + ".png"
_ARCHIVE_RELAY = b'{"msg_id":"archived-relay"}\n'
_ARCHIVE_CORPUS = b"# Archive\n\nArchived guide.\n"
_CORPUS_FILE = "9. Handbook.md"
_SEED_ASSETS = Path(__file__).resolve().parents[1] / "data" / "seed-assets"
_SEED_STATE_FILE = ".seed-state.json"
_TEMPLATE_ASSET = "templates/greeting.md"


def _write_asset_manifest(archive: ZipFile) -> None:
    file_count = total_bytes = 0
    for info in archive.infolist():
        if info.filename.startswith("assets/") and not info.is_dir():
            file_count += 1
            total_bytes += info.file_size
    archive.writestr("backup-manifest.json", json.dumps({
        "includes_assets": True,
        "asset_file_count": file_count,
        "asset_total_bytes": total_bytes,
        "empty_asset_categories": [],
        "asset_truncated": False,
        "asset_omitted_count": 0,
    }))


def _make_asset_backup(entries: dict[str, bytes]) -> bytes:
    """Recount files after editing a fixture so the restore reaches content validation."""
    stream = io.BytesIO()
    with ZipFile(stream, "w") as archive:
        for name, raw in entries.items():
            if name != "backup-manifest.json":
                archive.writestr(name, raw)
        _write_asset_manifest(archive)
    return stream.getvalue()


class HistoryRestoreTransactionTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = SupportStore(self.root / "live" / "support.sqlite")
        self.addCleanup(self.store.close)
        self.media = self.store.media_store
        assert self.media is not None
        self.relay = RelayEventStore(self.root / "relay.jsonl")
        self.relay.record_event({"msg_id": "live-relay"}, client_ip="127.0.0.1")
        self.live_log = self.relay.log_path.read_bytes()

        app = FastAPI()
        app.include_router(create_dashboard_router(
            admin_password="admin-test-password", public_origin="https://dashboard.example",
        ))
        app.state.support_pipeline = SupportPipeline(self.store)
        app.state.relay_store = self.relay
        self.client = _ASGIClient(app)
        self.headers = {
            "authorization": _basic_auth("admin", "admin-test-password"),
            "origin": "https://dashboard.example", "sec-fetch-site": "same-origin",
        }

        self.epoch = self.store.maintenance_epoch
        greeting = self._ingest("greeting", "greeting")
        self.greeting_seq = greeting.seq
        batch = self._ingest("question", "question").batch
        assert batch is not None
        self.batch_id = batch.batch_id
        inbound_image = self._ingest("pending-image", "image")
        self.pending_image_id = inbound_image.pending_media_attachment_id
        assert self.pending_image_id is not None
        self.reply_id = self.store.record_outbound_reply(
            account_id="library", reader_id="reader", trigger_kind="tier1_preset",
            trigger_ref_id=self.batch_id, content="unsent", delivery_mode="direct_https",
            status="pending", expected_maintenance_epoch=self.epoch,
        )
        self.live_image_id = self._save_image(self.store, _LIVE_NAME, _PNG + b"live bytes")

    def _ingest(self, msg_id: str, category: str):
        return self.store.ingest_event(
            {"to_user": "library", "from_user": "reader", "msg_id": msg_id,
             "msg_type": "image" if category == "image" else "text",
             "raw_body": '{"MediaId":"test-media"}', "content": msg_id},
            FilterDecision(category=category, reason="test", normalized_text=msg_id),
        )

    @staticmethod
    def _save_image(store: SupportStore, name: str, data: bytes) -> int:
        assert store.media_store is not None
        saved = store.media_store.save_bytes(data, storage_name=name)
        return store.create_outbound_image_attachment(
            account_id="library", reader_id="reader", mime_type=saved.mime_type,
            byte_size=saved.byte_size, storage_name=saved.storage_name, sha256=saved.sha256,
        )

    def _archive(self, *, with_log: bool = False, with_assets: bool = False) -> tuple[bytes, tuple[int, int]]:
        db = self.root / "archive" / "support.sqlite"
        with SupportStore(db) as source:
            ids = tuple(self._save_image(source, name, _PNG + data) for name, data in (
                (_LIVE_NAME, b"archived bytes"), (_SECOND_NAME, b"second image"),
            ))
            source.export_sqlite_backup(db)
        archive = io.BytesIO()
        with ZipFile(archive, "w") as backup:
            backup.write(db, "support.sqlite")
            for name in (_LIVE_NAME, _SECOND_NAME):
                backup.write(db.parent / "media" / name, f"media/{name}")
            if with_log:
                backup.writestr("relay-events.jsonl", _ARCHIVE_RELAY)
            if with_assets:
                backup.writestr(f"assets/corpus/{_CORPUS_FILE}", _ARCHIVE_CORPUS)
                _write_asset_manifest(backup)
        return archive.getvalue(), ids

    def _restore(self, filename: str, data: bytes, *, restore_assets: bool = False) -> dict[str, str]:
        boundary = "restore-fault-test"
        fields = f'--{boundary}\r\nContent-Disposition: form-data; name="confirm"\r\n\r\nyes\r\n'
        if restore_assets:
            fields += f'--{boundary}\r\nContent-Disposition: form-data; name="restore_assets"\r\n\r\nyes\r\n'
        body = (
            fields + f'--{boundary}\r\nContent-Disposition: form-data; name="backup_file"; filename="{filename}"\r\n\r\n'
        ).encode() + data + f"\r\n--{boundary}--\r\n".encode()
        response = self.client.request("POST", "/dashboard/admin/history/restore", body=body, headers={
            **self.headers, "content-type": f"multipart/form-data; boundary={boundary}",
        })
        self.assertEqual(response.status_code, 303, response.text)
        return {key: values[0] for key, values in parse_qs(urlsplit(response.headers["location"]).query).items()}

    def _export_archived_history(self, msg_id: str) -> Path:
        db = self.root / msg_id / "support.sqlite"
        with SupportStore(db) as source:
            source.ingest_event(
                {"to_user": "library", "from_user": "reader", "msg_id": msg_id,
                 "msg_type": "text", "content": "Archived consultation"},
                FilterDecision(category="question", reason="test", normalized_text="Archived consultation"),
            )
            source.export_sqlite_backup(db)
        return db

    def _assert_live_work(self, epoch: int) -> None:
        actual_epoch, pending = self.store.pending_inbound_replies()
        self.assertEqual(actual_epoch, epoch)
        self.assertEqual([(row["event_seq"], row["reply_kind"]) for row in pending], [
            (self.greeting_seq, "greeting"),
        ])
        self.assertEqual(self.store.get_batch(self.batch_id).status, "open")
        self.assertEqual(self.store.get_media_attachment(self.pending_image_id)["fetch_status"], "pending")
        image = self.store.claim_pending_inbound_image(epoch)
        self.assertIsNotNone(image)
        self.assertEqual(image["attachment_id"], self.pending_image_id)
        with closing(sqlite3.connect(self.store.db_path)) as connection:
            reply = connection.execute(
                "SELECT status, outbox_epoch FROM outbound_replies WHERE reply_id = ?", (self.reply_id,),
            ).fetchone()
        self.assertEqual(reply, ("pending", epoch))
        response = self.client.request("GET", f"/dashboard/media/{self.live_image_id}", headers=self.headers)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.content, _PNG + b"live bytes")
        self.assertEqual(self.relay.log_path.read_bytes(), self.live_log)

    def _restore_catalog_archive(self, db: Path, directory: Path, files: dict[str, bytes]) -> dict[str, str]:
        category = directory.name
        payload = _make_asset_backup({
            "support.sqlite": db.read_bytes(),
            "relay-events.jsonl": _ARCHIVE_RELAY,
            **{f"assets/{category}/{name}": raw for name, raw in files.items()},
        })
        with ZipFile(io.BytesIO(payload)) as backup:
            self.assertEqual(json.loads(backup.read("backup-manifest.json")), {
                "includes_assets": True,
                "asset_file_count": len(files),
                "asset_total_bytes": sum(len(raw) for raw in files.values()),
                "empty_asset_categories": [],
                "asset_truncated": False,
                "asset_omitted_count": 0,
            })
        dir_setting = "SUPPORT_DYNAMIC_PRESETS_DIR" if category == "presets" else f"SUPPORT_{category.upper()}_DIR"
        with patch.dict(os.environ, {dir_setting: str(directory)}):
            return self._restore("catalogs.zip", payload, restore_assets=True)

    def _assert_catalog_conflict_rejected(
        self, db: Path, category: str, *, archived: dict[str, bytes], live: dict[str, bytes],
    ) -> None:
        directory = self.store.db_path.parent / category
        directory.mkdir(exist_ok=True)
        for name, raw in live.items():
            (directory / name).write_bytes(raw)
        epoch = self.store.maintenance_epoch
        events = self.store.list_events()

        result = self._restore_catalog_archive(db, directory, archived)

        self.assertEqual(result["result"], "history-restore-corrupt")
        self.assertEqual(self.store.maintenance_epoch, epoch)
        self.assertEqual(self.store.list_events(), events)
        self.assertEqual(self.relay.log_path.read_bytes(), self.live_log)
        self.assertEqual(self.media.read_bytes(_LIVE_NAME), _PNG + b"live bytes")
        self.assertEqual({path.name: path.read_bytes() for path in directory.iterdir()}, live)

    def test_restore_rejects_duplicate_catalog_ids_in_distinct_files(self) -> None:
        db = self._export_archived_history("archived-catalogs")
        for category, filename in (
            ("templates", "greeting.md"),
            ("filters", "greeting.md"),
            ("policies", "article_cleaning_rules.md"),
            ("prompts", "clarify_question.md"),
        ):
            with self.subTest(category=category):
                seed = (_SEED_ASSETS / category / filename).read_bytes()
                self._assert_catalog_conflict_rejected(
                    db, category,
                    archived={filename: seed, "renamed.md": seed + b"\nBackup revision.\n"},
                    live={filename: seed + b"\nLocal revision.\n"},
                )

    def test_restore_rejects_conflicting_fixed_answers(self) -> None:
        def answer(preset_id: str, alias: str) -> bytes:
            return render_preset_markdown(
                preset_id=preset_id, title=alias, aliases=[alias], applicability="All readers",
                body="Check the library website for current information.",
            ).encode()

        db = self._export_archived_history("archived-presets")
        first = answer("library_hours", "Library hours")
        live = {"1. Live.md": answer("live_contact", "Library contacts")}
        for conflict, second in (
            ("duplicate-id", answer("library_hours", "Contact a librarian")),
            ("normalized-alias", answer("another_hours", "ＬＩＢＲＡＲＹ　ＨＯＵＲＳ？")),
        ):
            with self.subTest(conflict=conflict):
                self._assert_catalog_conflict_rejected(
                    db, "presets", archived={"1. A.md": first, "1. B.md": second}, live=live,
                )

    def test_restore_rejects_same_id_shadowed_by_retained_hidden_template(self) -> None:
        db = self._export_archived_history("archived-hidden-template")
        archived = render_template_markdown(
            template_id="custom_reply", title="Library notice", body="Backup notice.",
        ).encode()
        self._assert_catalog_conflict_rejected(
            db, "templates", archived={"custom_reply.md": archived},
            live={".custom-reply.md": archived.replace(b"Backup notice.", b"Live notice.")},
        )

    def test_restore_accepts_renamed_template_replacing_same_id(self) -> None:
        db = self._export_archived_history("archived-template-replacement")
        directory = self.store.db_path.parent / "templates"
        directory.mkdir()
        seed = (_SEED_ASSETS / "templates" / "greeting.md").read_bytes()
        previous = directory / "old-greeting.md"
        previous.write_bytes(seed + b"\nLocal revision.\n")

        result = self._restore_catalog_archive(db, directory, {"greeting.md": seed})

        self.assertEqual(result["result"], "history-restored")
        self.assertEqual(self.store.maintenance_epoch, self.epoch + 1)
        self.assertEqual([row["msg_id"] for row in self.store.list_events()], ["archived-template-replacement"])
        self.assertFalse(previous.exists())
        self.assertEqual((directory / "greeting.md").read_bytes(), seed)

    def test_invalid_sqlite_preserves_live_pending_work(self) -> None:
        shell = self.root / "shell.sqlite"
        with closing(sqlite3.connect(shell)) as connection:
            connection.execute("CREATE TABLE unrelated (id INTEGER)")
        result = self._restore(shell.name, shell.read_bytes())
        self.assertEqual(result["result"], "history-restore-corrupt")
        self._assert_live_work(self.epoch)

    def test_restore_rejects_live_database_larger_than_rollback_budget(self) -> None:
        archive, _ = self._archive()
        with ZipFile(io.BytesIO(archive)) as backup:
            budget = backup.getinfo("support.sqlite").file_size
        with self.store._lock, self.store._conn:
            self.store._conn.execute("CREATE TABLE rollback_volume AS SELECT zeroblob(131072)")
        with patch.object(dashboard_module.dashboard_backup, "MAX_BACKUP_SQLITE_BYTES", budget):
            result = self._restore("archive.zip", archive)
        self.assertEqual(result["result"], "history-restore-too-large")
        self._assert_live_work(self.epoch)

    def test_restore_rejects_live_relay_larger_than_rollback_budget(self) -> None:
        archive, _ = self._archive(with_log=True)
        with patch.object(dashboard_module.dashboard_backup, "MAX_BACKUP_RELAY_BYTES", len(_ARCHIVE_RELAY)):
            result = self._restore("archive.zip", archive)
        self.assertEqual(result["result"], "history-restore-too-large")
        self._assert_live_work(self.epoch)

    def test_sqlite_only_restore_rejects_oversized_pending_relay_snapshot(self) -> None:
        archive, _ = self._archive()
        pipeline = self.client.app.state.support_pipeline
        pending = {"msg_id": "pending-relay", "msg_type": "text", "from_user": "reader", "content": "message"}
        with (
            patch.object(pipeline, "ingest_sync", side_effect=sqlite3.OperationalError("busy")),
            self.assertRaises(sqlite3.OperationalError),
        ):
            self.relay.record_and_ingest(pipeline, pending, client_ip="127.0.0.1")
        self.live_log = self.relay.log_path.read_bytes()

        with patch.object(dashboard_module.dashboard_backup, "MAX_BACKUP_RELAY_BYTES", 1):
            result = self._restore("archive.zip", archive)
        self.assertEqual(result["result"], "history-restore-too-large")
        self._assert_live_work(self.epoch)
        self.relay.recover_pending(pipeline)
        self.assertIn("pending-relay", [event["msg_id"] for event in self.store.list_events()])

    def test_missing_manifest_and_bad_assets_only_block_selected_asset_restore(self) -> None:
        runtime = self.store.db_path.parent
        corpus = runtime / "corpus"
        corpus.mkdir()
        seed_state = runtime / ".seed-state.json"
        live_assets = {corpus / _CORPUS_FILE: b"# Live\n", seed_state: b"{}\n"}
        for path, content in live_assets.items():
            path.write_bytes(content)

        def read_assets() -> dict[Path, bytes]:
            return {path: path.read_bytes() for path in (*corpus.iterdir(), seed_state)}

        corpus_entry = f"assets/corpus/{_CORPUS_FILE}"
        with patch.object(dashboard_module.dashboard_backup, "MAX_UPLOAD_FILE_BYTES", len(_ARCHIVE_CORPUS)):
            for case, member, content in (
                ("legacy-no-manifest", corpus_entry, _ARCHIVE_CORPUS),
                ("bad-utf8", corpus_entry, b"\xff"),
                ("bad-seed-state", "assets/.seed-state.json", b"{"),
                ("oversized-asset", corpus_entry, _ARCHIVE_CORPUS + b"\n"),
                ("unknown-layout", "assets/legacy/guide.md", _ARCHIVE_CORPUS),
            ):
                with self.subTest(case=case):
                    archived_id = f"archived-{case}"
                    db = self._export_archived_history(archived_id)
                    stream = io.BytesIO()
                    with ZipFile(stream, "w") as archive:
                        archive.write(db, "support.sqlite")
                        for name, raw in {corpus_entry: _ARCHIVE_CORPUS, member: content}.items():
                            archive.writestr(name, raw)
                        if case != "legacy-no-manifest":
                            _write_asset_manifest(archive)
                    payload = stream.getvalue()
                    self._ingest(f"live-{case}", "greeting")
                    live_events = self.store.list_events()

                    result = self._restore("legacy.zip", payload, restore_assets=True)
                    expected = "history-restore-too-large" if case == "oversized-asset" else "history-restore-corrupt"
                    self.assertEqual(result["result"], expected)
                    self.assertEqual(self.store.list_events(), live_events)
                    self.assertEqual(read_assets(), live_assets)

                    result = self._restore("legacy.zip", payload)
                    self.assertEqual(result["result"], "history-restored")
                    self.assertEqual(
                        [(event["msg_id"], event["content"]) for event in self.store.list_events()],
                        [(archived_id, "Archived consultation")],
                    )
                    self.assertEqual(read_assets(), live_assets)

    def test_legacy_unsafe_zip_entries_block_history_only_restore(self) -> None:
        db = self._export_archived_history("archived-unsafe-zip")
        corpus = self.store.db_path.parent / "corpus"
        corpus.mkdir()
        live_asset = corpus / _CORPUS_FILE
        live_asset.write_bytes(b"# Live\n")
        live_events = self.store.list_events()
        link = ZipInfo(f"assets/corpus/{_CORPUS_FILE}")
        link.create_system = 3
        link.external_attr = stat.S_IFLNK << 16

        for case, member in (("unsafe-path", "assets/corpus/../escape.md"), ("symlink", link)):
            with self.subTest(case=case):
                stream = io.BytesIO()
                with ZipFile(stream, "w") as archive:
                    archive.write(db, "support.sqlite")
                    archive.writestr(member, b"another-guide.md")

                result = self._restore("legacy.zip", stream.getvalue())
                self.assertEqual(result["result"], "history-restore-corrupt")
                self.assertEqual(self.store.list_events(), live_events)
                self.assertEqual({path: path.read_bytes() for path in corpus.iterdir()}, {live_asset: b"# Live\n"})

    def _assert_partial_asset_restore_rejected(
        self, db: Path, *, archived: dict[str, bytes], live: dict[str, bytes], expected_result: str,
    ) -> None:
        runtime = self.store.db_path.parent
        for name, raw in live.items():
            path = runtime / name
            path.parent.mkdir(exist_ok=True)
            path.write_bytes(raw)
        events = self.store.list_events()
        epoch = self.store.maintenance_epoch
        payload = _make_asset_backup({
            "support.sqlite": db.read_bytes(),
            "relay-events.jsonl": _ARCHIVE_RELAY,
            **{f"assets/{name}": raw for name, raw in archived.items()},
        })

        with patch.dict(os.environ, clear=True):
            result = self._restore("partial-assets.zip", payload, restore_assets=True)

        self.assertEqual(result["result"], expected_result)
        self.assertEqual(self.store.maintenance_epoch, epoch)
        self.assertEqual(self.store.list_events(), events)
        self.assertEqual(self.relay.log_path.read_bytes(), self.live_log)
        self.assertEqual(self.media.read_bytes(_LIVE_NAME), _PNG + b"live bytes")
        self.assertEqual({
            path.relative_to(runtime).as_posix(): path.read_bytes()
            for pattern in ("templates/*.md", "corpus/*.md", _SEED_STATE_FILE)
            for path in runtime.glob(pattern)
        }, live)

    def test_partial_restore_rejects_oversized_merged_seed_state(self) -> None:
        db = self._export_archived_history("archived-merged-seed")
        template = (_SEED_ASSETS / _TEMPLATE_ASSET).read_bytes()
        local_seed = json.dumps({
            "schema_version": 1,
            "seeded_categories": {"corpus": {"seeded": True, "source": "L" * (36 * 1024)}},
        }).encode()
        archive_seed = json.dumps({
            "schema_version": 1,
            "seeded_categories": {"templates": {"seeded": True, "source": "B" * (36 * 1024)}},
        }).encode()

        self._assert_partial_asset_restore_rejected(
            db,
            archived={_TEMPLATE_ASSET: template + b"\nArchived revision.\n", _SEED_STATE_FILE: archive_seed},
            live={_TEMPLATE_ASSET: template, _SEED_STATE_FILE: local_seed},
            expected_result="history-restore-too-large",
        )

    def test_restore_rejects_seed_marker_that_exceeds_asset_budget(self) -> None:
        db = self._export_archived_history("archived-missing-seed")
        template = (_SEED_ASSETS / _TEMPLATE_ASSET).read_bytes()
        archived = {_TEMPLATE_ASSET: template + b"\nArchived revision.\n"}
        for setting, budget in (
            ("_MAX_BACKUP_ASSETS_TOTAL_BYTES", len(archived[_TEMPLATE_ASSET])),
            ("_MAX_BACKUP_ASSET_FILES", 1),
        ):
            with self.subTest(setting=setting), patch.object(dashboard_module.dashboard_backup, setting, budget):
                self._assert_partial_asset_restore_rejected(
                    db, archived=archived, live={_TEMPLATE_ASSET: template}, expected_result="history-restore-too-large",
                )

    def test_restore_rejects_invalid_seed_state_types(self) -> None:
        db = self._export_archived_history("archived-invalid-seed")
        template = (_SEED_ASSETS / _TEMPLATE_ASSET).read_bytes()
        seed = {"schema_version": 1, "seeded_categories": {"templates": {"seeded": True}}}
        for key, value in (
            ("schema_version", {"version": 1}),
            ("schema_version", True),
            ("seeded_categories", ["templates"]),
        ):
            with self.subTest(field=key, value=value):
                self._assert_partial_asset_restore_rejected(
                    db,
                    archived={
                        _TEMPLATE_ASSET: template + b"\nArchived revision.\n",
                        _SEED_STATE_FILE: json.dumps({**seed, key: value}).encode(),
                    },
                    live={_TEMPLATE_ASSET: template, _SEED_STATE_FILE: json.dumps(seed).encode()},
                    expected_result="history-restore-corrupt",
                )

    def test_partial_restore_counts_retained_managed_assets_toward_budget(self) -> None:
        db = self._export_archived_history("archived-retained-assets")
        template = (_SEED_ASSETS / _TEMPLATE_ASSET).read_bytes()
        live = {_TEMPLATE_ASSET: template, f"corpus/{_CORPUS_FILE}": b"# Retained\n\n" + b"R" * 512 + b"\n"}
        archived = {
            _TEMPLATE_ASSET: template + b"\nArchived revision.\n",
            _SEED_STATE_FILE: b'{"schema_version":1,"seeded_categories":{"templates":{"seeded":true}}}',
        }
        for setting, budget in (
            ("_MAX_BACKUP_ASSETS_TOTAL_BYTES", sum(map(len, live.values()))),
            ("_MAX_BACKUP_ASSET_FILES", 2),
        ):
            with self.subTest(setting=setting), patch.object(dashboard_module.dashboard_backup, setting, budget):
                self._assert_partial_asset_restore_rejected(
                    db, archived=archived, live=live, expected_result="history-restore-too-large",
                )

    def test_restore_rejects_live_asset_bytes_and_count_over_rollback_budget(self) -> None:
        archive, _ = self._archive(with_log=True, with_assets=True)
        corpus = self.store.db_path.parent / "corpus"
        corpus.mkdir()
        # The target fits including its marker; only the previous snapshot exceeds the budget.
        seed = b'{"seeded_categories":{"corpus":{"seeded":true}}}'
        (corpus.parent / _SEED_STATE_FILE).write_bytes(seed)
        live = {corpus / _CORPUS_FILE: b"A" * 20, corpus / "9. Live.md": b"B" * 20}
        for path, content in live.items():
            path.write_bytes(content)

        for setting, budget in (
            ("_MAX_BACKUP_ASSETS_TOTAL_BYTES", len(_ARCHIVE_CORPUS) + len(seed)),
            ("_MAX_BACKUP_ASSET_FILES", 2),
        ):
            with self.subTest(setting=setting), patch.object(dashboard_module.dashboard_backup, setting, budget):
                result = self._restore("archive.zip", archive, restore_assets=True)
                self.assertEqual(result["result"], "history-restore-too-large")
                self.assertEqual({path: path.read_bytes() for path in corpus.iterdir()}, live)
                self.assertEqual(list(self.store.db_path.parent.glob(".*.history-assets*")), [])
        self._assert_live_work(self.epoch)

    def test_replay_preserves_prepared_external_seed_state(self) -> None:
        directory = self.root / "external" / "bank"
        directory.mkdir(parents=True)
        marker = directory / _SEED_STATE_FILE
        marker.write_text('{"source":"original"}', encoding="utf-8")
        dirs = {"eval": directory}
        with patch("support_backend.assets_migration._now_iso", return_value="2026-12-22T12:00:00+08:00"):
            dashboard_module.stage_asset_restore(
                self.store.db_path, self.epoch + 1, {"eval": {"cases.jsonl": ""}}, None,
                dirs, max_bytes=4096, max_files=10,
            )
        marker.write_text('{"source":"changed"}', encoding="utf-8")
        recover_asset_restore(self.store.db_path, self.epoch + 1, dirs)
        restored = json.loads(marker.read_bytes())
        self.assertEqual(restored["source"], "original")
        self.assertEqual(restored["seeded_categories"]["eval"]["seeded_at"], "2026-12-22T12:00:00+08:00")
        self.assertEqual((directory / "cases.jsonl").read_bytes(), b"")

    def test_replay_legacy_journal_merges_incoming_marker(self) -> None:
        db = self.store.db_path
        directory = db.parent / "eval"
        marker = db.parent / _SEED_STATE_FILE
        marker.write_bytes(b'{"seeded_categories":{"templates":{"seeded":true}}}')
        with ZipFile(db.with_name(f".{db.name}.history-assets"), "w") as archive:
            archive.writestr("target/eval/0", b"")
            archive.writestr("target/seed", b'{"snapshot":"archive"}')
            archive.writestr("manifest.json", json.dumps({
                "epoch": self.epoch + 1, "paths": {"eval": str(directory.resolve())},
                "target": {"eval": ["cases.jsonl"]},
            }))
        recover_asset_restore(db, self.epoch + 1, {"eval": directory})
        restored = json.loads(marker.read_bytes())
        self.assertEqual(restored["snapshot"], "archive")
        for category in ("eval", "templates"):
            self.assertIs(restored["seeded_categories"][category]["seeded"], True)
        self.assertEqual((directory / "cases.jsonl").read_bytes(), b"")

    def test_startup_replays_large_binary_asset_after_interrupted_rollback(self) -> None:
        archive, _ = self._archive(with_assets=True)
        corpus = self.store.db_path.parent / "corpus"
        corpus.mkdir()
        live = corpus / _CORPUS_FILE
        original = b"original asset\xff\r\n" * 5000
        live.write_bytes(original)
        with (
            patch.object(self.relay, "finish_history_restore", side_effect=OSError("publication interrupted")),
            patch.object(dashboard_module, "_restore_backup_asset_targets", side_effect=OSError("undo interrupted")),
        ):
            result = self._restore("archive.zip", archive, restore_assets=True)
        self.assertEqual(result["result"], "history-restore-failed")
        self.assertEqual(self.store.maintenance_epoch, self.epoch + 2)
        self.assertEqual(live.read_bytes(), _ARCHIVE_CORPUS)

        self.assertTrue(recover_asset_restore(self.store.db_path, self.epoch + 2, {"corpus": corpus}))
        self.assertEqual(live.read_bytes(), original)
        self._assert_live_work(self.epoch + 2)

    def test_refused_commit_preserves_live_pending_work_and_images(self) -> None:
        archive, _ = self._archive()
        refused = False

        def refuse_first_commit(action: int, operation: str, *_: object) -> int:
            nonlocal refused
            if action == sqlite3.SQLITE_TRANSACTION and operation == "COMMIT" and not refused:
                refused = True
                return sqlite3.SQLITE_DENY
            return sqlite3.SQLITE_OK

        self.store._conn.set_authorizer(refuse_first_commit)
        try:
            result = self._restore("archive.zip", archive)
        finally:
            self.store._conn.set_authorizer(None)
        self.assertTrue(refused)
        self.assertEqual(result["result"], "history-restore-corrupt")
        self._assert_live_work(self.epoch)
        self.assertCountEqual(self.media.list_existing_files(), [_LIVE_NAME])

    def test_relay_publish_failure_restores_live_work_and_original_image(self) -> None:
        archive, _ = self._archive(with_log=True)
        publish = self.relay.publish_history_restore

        def fail_after_publish(epoch: int) -> None:
            publish(epoch)
            raise OSError("relay publication interrupted")

        path = self.media.root_dir / _LIVE_NAME
        with path.open("rb") as original, patch.object(
            self.relay, "publish_history_restore", side_effect=fail_after_publish,
        ):
            result = self._restore("archive.zip", archive)
            self.assertEqual(result["result"], "history-restore-failed")
            self._assert_live_work(self.epoch + 2)
            self.assertTrue(os.path.samestat(os.fstat(original.fileno()), path.stat()))
        self.assertCountEqual(self.media.list_existing_files(), [_LIVE_NAME])

    def test_restore_quarantines_sending_and_cancels_pending_replies_before_dispatch(self) -> None:
        backup = self.root / "outbox-source" / "support.sqlite"
        with SupportStore(backup) as source:
            for number, status in enumerate(("sending", "pending")):
                inbound = source.ingest_event(
                    {"to_user": "library", "from_user": "reader", "msg_id": f"outbox-{number}",
                     "msg_type": "text", "content": "图书馆几点开门？"},
                    FilterDecision(category="question", reason="normal", normalized_text="图书馆几点开门？"),
                )
                assert inbound.batch is not None
                outcome = source.flush_batch(inbound.batch.batch_id)
                batch = outcome.batch
                assert batch is not None
                run_id = source.record_triage_run(
                    batch_id=batch.batch_id, account_id=batch.account_id, reader_id=batch.reader_id,
                    generation=batch.generation, clarified_already=False, stage_path="tier2_short",
                    reply_preview=f"回信 {number}",
                    outbound=("tier2_short", batch.batch_id, inbound.seq),
                )
                if status == "sending":
                    with source._lock, source._conn:
                        source._conn.execute(
                            "UPDATE outbound_replies SET status = 'sending' WHERE outbox_run_id = ?", (run_id,),
                        )
            source.export_sqlite_backup(backup)

        self.store.restore_from_sqlite(backup)
        statuses = {
            row["content"]: row["status"] for row in self.store.list_outbound_replies()
        }
        self.assertEqual(statuses, {"回信 0": "unknown", "回信 1": "cancelled"})
        _, pending = self.store.recover_pending_outbound_replies()
        self.assertEqual(pending, [])

        sent: list[str] = []
        pipeline = SupportPipeline(self.store, auto_reply_enabled=True, send_text_fn=lambda _r, text: sent.append(text))

        async def dispatch_after_restore() -> None:
            try:
                await pipeline.start()
                await pipeline.wait_for_idle()
            finally:
                await pipeline.stop()

        asyncio.run(dispatch_after_restore())
        self.assertEqual(sent, [])
        statuses = {row["content"]: row["status"] for row in self.store.list_outbound_replies()}
        self.assertEqual(statuses, {"回信 0": "unknown", "回信 1": "cancelled"})

    def test_partial_image_publication_reports_pending_and_keeps_images_readable(self) -> None:
        archive, (first, second) = self._archive()
        link = os.link
        publish_attempts = 0
        failed_name: str | None = None

        def fail_image_link(src, dst, *args, **kwargs):
            nonlocal failed_name, publish_attempts
            target = Path(dst)
            if target.parent == self.media.root_dir and target.name != _LIVE_NAME:
                publish_attempts += 1
                if publish_attempts == 2:
                    failed_name = target.name
                    raise PermissionError("image publication interrupted")
            return link(src, dst, *args, **kwargs)

        with patch.object(os, "link", fail_image_link):
            result = self._restore("archive.zip", archive)
            self.assertEqual(result["result"], "history-restore-media-pending")
            self.assertEqual(result["media"], "1")
            self.assertEqual(result["media_pending"], "1")
            notice, level = _admin_notice_from_params(
                result["result"], {"media": result["media"], "media_pending": result["media_pending"]},
            )
            self.assertEqual(level, "warn")
            self.assertIn("仍有 1 张在内部暂存且可读取", notice)
            for attachment, data in ((first, b"archived bytes"), (second, b"second image")):
                response = self.client.request("GET", f"/dashboard/media/{attachment}", headers=self.headers)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.content, _PNG + data)
            self.assertIsNotNone(failed_name)
            self.assertFalse((self.media.root_dir / failed_name).exists())

        for _ in range(2):
            with SupportStore(self.store.db_path) as reopened:
                self.assertEqual(reopened.maintenance_epoch, self.epoch + 1)
                self.assertEqual(reopened.media_store.read_bytes(_SECOND_NAME), _PNG + b"second image")
