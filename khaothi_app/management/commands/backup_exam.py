import sqlite3

from django.core.management.base import BaseCommand, CommandError

from ...services.exam_backup import backup, watch


class Command(BaseCommand):
    help = "Tạo bản sao khảo thí đã kiểm tra, mặc định một lần mỗi ngày."

    def add_arguments(self, parser):
        mode = parser.add_mutually_exclusive_group()
        mode.add_argument("--extra", action="store_true")
        mode.add_argument("--watch", action="store_true")

    def handle(self, *args, **options):
        if options["watch"]:
            watch()
            return
        try:
            path = backup(force=options["extra"])
        except (OSError, sqlite3.Error) as exc:
            raise CommandError(
                "Không tạo được bản sao. Kiểm tra tệp, quyền ghi và dung lượng."
            ) from exc
        self.stdout.write(
            f"Đã sao lưu · {path.name}" if path else "Đã có bản sao hôm nay."
        )
