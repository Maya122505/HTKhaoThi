"""Daily local SQLite backups. Publish only completely verified directories."""

import hashlib
import json
import logging
import shutil
import sqlite3
import tempfile
import threading
import time
from contextlib import closing
from pathlib import Path

from django.conf import settings
from django.core.management.base import CommandError
from django.utils import timezone

logger = logging.getLogger(__name__)
_worker = None
_lock = threading.Lock()


def files(root):
    if root.is_symlink() or root.is_junction():
        raise CommandError("Không sao lưu liên kết thư mục.")
    if not root.exists():
        return
    if not root.is_dir():
        raise CommandError("Sai thư mục tệp nguồn.")
    for item in root.iterdir():
        if item.is_symlink() or item.is_junction():
            raise CommandError("Tệp liên kết không được hỗ trợ.")
        if item.is_dir():
            yield from files(item)
        elif item.is_file():
            yield item
        else:
            raise CommandError("Không thể sao lưu tệp đặc biệt.")


def checksums(folder):
    result = {}
    for file in files(folder):
        if file == folder / "manifest.json":
            continue
        with file.open("rb") as stream:
            result[file.relative_to(folder).as_posix()] = hashlib.file_digest(
                stream, "sha256"
            ).hexdigest()
    return result


def verify_manifest(folder):
    try:
        expected = json.loads((folder / "manifest.json").read_text("utf8"))
        if not expected or expected != checksums(folder):
            raise CommandError("Nội dung bản sao không khớp manifest.")
    except (OSError, ValueError) as exc:
        raise CommandError("Không đọc được manifest.") from exc


def root_dir():
    return Path(settings.EXAM_BACKUP_ROOT)


def export_native_firestore(stage):
    """Include native collections that cannot be recovered from SQLite alone."""
    collections = []
    if settings.FIREBASE_NATIVE_REMINDERS:
        from .firestore_reminders import COLLECTION, AUDIT_COLLECTION
        collections.extend((COLLECTION, AUDIT_COLLECTION))
    if settings.FIREBASE_NATIVE_PORTAL:
        from ..models import SuKienCongSinhVien
        from ..management.commands.firestore_migrate import collection_name
        collections.append(collection_name(SuKienCongSinhVien))
    if settings.FIREBASE_NATIVE_RESULTS:
        from .firestore_results import RECEIPT_COLLECTION
        collections.append(RECEIPT_COLLECTION)
    if settings.FIREBASE_NATIVE_INVIGILATION:
        from .firestore_invigilation import CONFIRMATION_COLLECTION
        collections.append(CONFIRMATION_COLLECTION)
    from .firestore_attendance import native_events_enabled
    if native_events_enabled():
        from .firestore_attendance import EVENT_COLLECTION
        collections.append(EVENT_COLLECTION)
    if not collections:
        return
    from .firebase_client import get_firestore_client
    try:
        client = get_firestore_client()
        data = {name: {doc.id: doc.to_dict() for doc in client.collection(name).stream(timeout=30)} for name in collections}
        (stage / 'firestore-native.json').write_text(json.dumps(data, ensure_ascii=False, sort_keys=True), 'utf8')
    except Exception as exc:
        raise CommandError('Không thể sao lưu dữ liệu Firestore native. Bản sao chưa được công bố.') from exc


def backup(*, force=False, source=None):
    from ..management.commands.verify_exam_restore import check_snapshot

    db = Path(source or settings.DATABASES["default"]["NAME"])
    if not db.is_file() or not db.stat().st_size:
        raise CommandError("Thiếu CSDL SQLite.")
    root = root_dir()
    inputs = {
        "private_uploads": Path(settings.PRIVATE_UPLOAD_ROOT),
        "media": Path(settings.MEDIA_ROOT),
    }
    if (
        root.is_symlink()
        or root.is_junction()
        or any(root.resolve().is_relative_to(p.resolve()) for p in inputs.values())
    ):
        raise CommandError("Thư mục sao lưu không hợp lệ.")
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    name = (
        timezone.localdate().isoformat()
        if not force
        else timezone.localtime().strftime("%Y-%m-%d-%H%M%S-%f")
    )
    target = root / name
    if target.exists():
        if (
            not force
            and (target / "manifest.json").is_file()
            and (target / "db.sqlite3").is_file()
        ):
            return None
        raise CommandError("Đã có thư mục trùng tên. Kiểm tra trước khi sao lưu.")
    with tempfile.TemporaryDirectory(dir=root, prefix=".pending-") as temp:
        stage = Path(temp) / "snapshot"
        stage.mkdir(mode=0o700)
        with (
            closing(
                sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True)
            ) as src,
            closing(sqlite3.connect(stage / "db.sqlite3")) as dst,
        ):
            src.backup(dst, pages=512)
            for label, base in inputs.items():
                (stage / label).mkdir()
                for file in files(base):
                    dest = stage / label / file.relative_to(base)
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(file, dest)
            check_snapshot(dst, stage / "private_uploads", stage / "media")
        export_native_firestore(stage)
        (stage / "manifest.json").write_text(
            json.dumps(checksums(stage), sort_keys=True), "utf8"
        )
        verify_manifest(stage)
        try:
            stage.rename(target)
        except OSError:
            if not force and (target / "manifest.json").is_file():
                return None
            raise
    return target


def watch():
    while True:
        try:
            backup()
        except (OSError, sqlite3.Error, CommandError):
            logger.error(
                "Sao lưu khảo thí thất bại. Kiểm tra dung lượng, migration và tệp đính kèm."
            )
        time.sleep(900)


def start_worker():
    global _worker
    if not settings.EXAM_BACKUP_ENABLED:
        return
    with _lock:
        if not _worker or not _worker.is_alive():
            _worker = threading.Thread(target=watch, daemon=True, name="exam-backup")
            _worker.start()
