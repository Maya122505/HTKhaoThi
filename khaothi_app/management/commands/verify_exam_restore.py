"""Rehearse a SQLite restore in memory, without changing the live database."""

import sqlite3
from contextlib import closing
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db.migrations.loader import MigrationLoader

from ...models import HoSoVangThi, PhieuGiaoNhan


def readable_attachment(name, private, media, *, receipt):
    if not name or chr(92) in name or ".." in name.split("/"):
        return False
    if receipt and name.startswith("bien_ban_giao_nhan/"):
        root = media
    elif name.startswith("handover/" if receipt else "absence_evidence/"):
        root = private
    else:
        return False
    try:
        root = root.resolve(strict=True)
        path = (root / name).resolve(strict=True)
        if not path.is_relative_to(root) or not path.is_file():
            return False
        with path.open("rb") as stream:
            return bool(stream.read(1))
    except (OSError, ValueError, RuntimeError):
        return False


def check_snapshot(db, private, media):
    if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise CommandError("SQLite integrity_check thất bại.")
    if db.execute("PRAGMA foreign_key_check").fetchone():
        raise CommandError("Phát hiện tham chiếu khóa ngoại không hợp lệ.")
    versions = set(db.execute("SELECT app, name FROM django_migrations"))
    expected = {
        node for node in MigrationLoader(None).graph.nodes if node[0] == "khaothi_app"
    }
    if not expected or not expected.issubset(versions):
        raise CommandError("Bản sao thiếu migration hiện tại của phân hệ khảo thí.")
    count = missing = 0
    for model, field in (
        (PhieuGiaoNhan, "bien_ban_giao_nhan"),
        (HoSoVangThi, "tep_minh_chung_file"),
    ):
        table = model._meta.db_table
        column = model._meta.get_field(field).column
        columns = {row[1] for row in db.execute(f'PRAGMA table_info("{table}")')}
        if column not in columns:
            raise CommandError("Thiếu cột tham chiếu tệp trong bản sao.")
        for (name,) in db.execute(f'SELECT "{column}" FROM "{table}"'):
            if name:
                count += 1
                if not readable_attachment(
                    name, private, media, receipt=model is PhieuGiaoNhan
                ):
                    missing += 1
    if missing:
        raise CommandError(
            f"Có {missing}/{count} tham chiếu tệp thiếu, rỗng hoặc không đọc được."
        )
    return count


class Command(BaseCommand):
    help = "Verify a local SQLite restore in RAM and check exam file references."
    requires_system_checks = ()

    def add_arguments(self, parser):
        parser.add_argument(
            "--snapshot",
            type=Path,
            help="Directory with db.sqlite3, private_uploads and media",
        )

    def handle(self, *args, **options):
        root = options["snapshot"]
        if root is not None:
            if (root / "manifest.json").exists() or (
                root.name[:10].count("-") == 2 and root.name[:4].isdigit()
            ):
                from ...services.exam_backup import verify_manifest

                verify_manifest(root)
            source = root / "db.sqlite3"
            private, media = root / "private_uploads", root / "media"
        else:
            source = Path(settings.DATABASES["default"]["NAME"])
            private, media = (
                Path(settings.PRIVATE_UPLOAD_ROOT),
                Path(settings.MEDIA_ROOT),
            )
        if not source.is_file() or source.stat().st_size == 0:
            raise CommandError("Không tìm thấy CSDL SQLite hợp lệ.")
        try:
            uri = source.resolve().as_uri() + "?mode=ro"
            with (
                closing(sqlite3.connect(uri, uri=True)) as origin,
                closing(sqlite3.connect(":memory:")) as restored,
            ):
                origin.backup(restored)
                count = check_snapshot(restored, private, media)
        except sqlite3.Error as exc:
            raise CommandError(
                "Không đọc được SQLite hoặc thiếu bảng cần thiết."
            ) from exc
        self.stdout.write(
            self.style.SUCCESS(
                f"OK · SQLite trong RAM · toàn vẹn, khóa ngoại, migration khảo thí · {count} tham chiếu tệp đọc được."
            )
        )
