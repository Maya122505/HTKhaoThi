"""Component marks are independent from the final exam and approved course totals."""

import json
from decimal import Decimal, InvalidOperation
from hashlib import sha256

from django.db import transaction
from django.utils import timezone

from ..models import (
    AuditLog,
    BangDiemHocPhan,
    CauHinhDiemHocPhan,
    ComponentSheet,
    ComponentUnlock,
    DiemThanhPhan,
    LichSuDiemThanhPhan,
    LopHocPhanSinhVien,
)
from .regulation_codes import normalize_regulation_code as rule


class GradeError(Exception):
    def __init__(self, message, status=409):
        super().__init__(message)
        self.status = status


def note(value):
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= 500:
        raise GradeError("Nhập lý do từ 1 đến 500 ký tự.", 400)
    return value.strip()


def check_grade(value, cfg):
    if not isinstance(value, (str, int, float, Decimal)) or isinstance(value, bool):
        raise GradeError("Điểm không hợp lệ.", 400)
    try:
        score = Decimal(str(value).strip().replace(",", "."))
    except (InvalidOperation, ValueError) as exc:
        raise GradeError("Điểm không hợp lệ.", 400) from exc
    if (
        not score.is_finite()
        or score < 0
        or score > cfg.thang_diem_toi_da
        or -score.as_tuple().exponent > cfg.so_chu_so_thap_phan
    ):
        raise GradeError(
            f"Điểm từ 0 đến {cfg.thang_diem_toi_da}, tối đa {cfg.so_chu_so_thap_phan} chữ số thập phân.",
            400,
        )
    return score


class GradeBook:
    """Call mutating operations in an atomic block after locking the course."""

    @classmethod
    def from_firestore(cls, course, actor):
        """Load a read projection for the grade screen and Excel export."""
        from ..models import SinhVien
        from .firestore_repository import FirestoreRepository, model_from_record

        book = cls.__new__(cls)
        book.course, book.actor = course, actor
        sheet_rows = FirestoreRepository(ComponentSheet).list(filters={'course_id': course.pk}, limit=1)
        book.sheet = model_from_record(ComponentSheet, sheet_rows[0]) if sheet_rows else ComponentSheet(course=course)
        configs = FirestoreRepository(CauHinhDiemHocPhan).list(filters={'hoc_phan_id': course.hoc_phan_id})
        book.configs = [model_from_record(CauHinhDiemHocPhan, row) for row in sorted(configs, key=lambda row: row['_source_pk'])]
        book.columns = {str(c.pk): c for c in book.configs if c.loai_diem == 'ThanhPhan'}
        enrollments = FirestoreRepository(LopHocPhanSinhVien).list(filters={'lop_hp_id': course.pk})
        students = FirestoreRepository(SinhVien).get_many(row['sinh_vien_id'] for row in enrollments)
        book.students = {key: model_from_record(SinhVien, row) for key, row in sorted(students.items())}
        book.enrollments = []
        for row in sorted(enrollments, key=lambda row: row['sinh_vien_id']):
            item = model_from_record(LopHocPhanSinhVien, row)
            item.sinh_vien = book.students[item.sinh_vien_id]
            book.enrollments.append(item)
        book.marks = [model_from_record(DiemThanhPhan, row) for row in FirestoreRepository(DiemThanhPhan).list(filters={'lop_hp_id': course.pk})]
        book.scores = {(row.sinh_vien_id, str(row.cau_hinh_id)): str(row.diem) for row in book.marks}
        book.totals = {row['sinh_vien_id']: model_from_record(BangDiemHocPhan, row) for row in FirestoreRepository(BangDiemHocPhan).list(filters={'lop_hp_id': course.pk})}
        requests = FirestoreRepository(ComponentUnlock)
        history = requests.list(filters={'sheet_id': book.sheet.pk}) if book.sheet.pk else []
        book.last = model_from_record(ComponentUnlock, max(history, key=lambda row: row['_source_pk'])) if history else None
        book.pending = bool(book.last and book.last.status == 'PENDING')
        grant = requests.get(book.sheet.reopened_by_request_id) if book.sheet.reopened_by_request_id else None
        book.grant = set(grant['columns']) if actor and grant and grant['requested_by_id'] == actor.pk else set()
        book.draft = book.sheet.draft if actor and book.sheet.draft_by_id == actor.pk else []
        book.now = timezone.now()
        return book

    def __init__(self, course, actor, *, locking=False):
        self.course = course
        self.actor = actor

        def rows(model):
            return model.objects.select_for_update() if locking else model.objects.all()

        self.sheet = rows(ComponentSheet).filter(
            course=course
        ).first() or ComponentSheet(course=course)
        self.columns = {
            str(c.pk): c
            for c in rows(CauHinhDiemHocPhan)
            .filter(hoc_phan=course.hoc_phan, loai_diem="ThanhPhan")
            .order_by("pk")
        }
        self.students = {
            e.sinh_vien_id: e.sinh_vien
            for e in rows(LopHocPhanSinhVien)
            .filter(lop_hp=course)
            .select_related("sinh_vien")
            .order_by("sinh_vien_id")
        }
        self.scores = {
            (d.sinh_vien_id, str(d.cau_hinh_id)): str(d.diem)
            for d in rows(DiemThanhPhan).filter(lop_hp=course)
        }
        self.totals = {
            t.sinh_vien_id: t for t in rows(BangDiemHocPhan).filter(lop_hp=course)
        }
        self.last = self.sheet.requests.first() if self.sheet.pk else None
        self.pending = bool(self.last and self.last.status == "PENDING")
        grant = self.sheet.reopened_by_request
        self.grant = (
            set(grant.columns) if grant and grant.requested_by_id == actor.pk else set()
        )
        self.draft = self.sheet.draft if self.sheet.draft_by_id == actor.pk else []
        self.now = timezone.now()

    def version(self):
        state = [
            self.course.pk,
            self.actor.pk,
            self.sheet.revision,
            [
                [
                    k,
                    c.ten_cot_diem,
                    c.ma_quy_che_dao_tao,
                    c.trong_so,
                    c.thang_diem_toi_da,
                    c.so_chu_so_thap_phan,
                    c.thoi_gian_mo_cong,
                    c.thoi_gian_khoa_cong,
                ]
                for k, c in self.columns.items()
            ],
            [[s, v.ma_quy_che_dao_tao] for s, v in self.students.items()],
            sorted(self.scores.items()),
            sorted((s, t.trang_thai) for s, t in self.totals.items()),
        ]
        return sha256(json.dumps(state, default=str).encode()).hexdigest()

    def check_version(self, version):
        if version != self.version():
            raise GradeError(
                "Dữ liệu lớp đã thay đổi. Hãy tải lại bảng điểm hoặc xuất lại tệp Excel."
            )

    def open_column(self, c):
        return bool(
            c.ma_quy_che_dao_tao
            and not self.sheet.sealed_at
            and not self.pending
            and (not c.thoi_gian_mo_cong or self.now >= c.thoi_gian_mo_cong)
            and (
                not c.thoi_gian_khoa_cong
                or self.now <= c.thoi_gian_khoa_cong
                or str(c.pk) in self.grant
            )
        )

    def approved(self, sid):
        return sid in self.totals and self.totals[sid].trang_thai == "DaDuyet"

    def status(self):
        last = self.last
        return {
            "version": self.version(),
            "sealed": bool(self.sheet.sealed_at),
            "sealed_at": self.sheet.sealed_at,
            "pending": self.pending,
            "reopened": bool(self.sheet.reopened_by_request_id),
            "draft": self.draft,
            "draft_at": self.sheet.draft_at if self.draft else None,
            "can_request": self.can_request(),
            "last_request": (
                {
                    "status": last.status,
                    "reason": last.reason,
                    "note": last.decision_note,
                }
                if last and last.requested_by_id == self.actor.pk
                else None
            ),
        }

    def can_request(self):
        return bool(
            not self.pending
            and self.columns
            and any(not self.approved(s) for s in self.students)
            and (
                self.sheet.sealed_at
                or any(
                    c.thoi_gian_khoa_cong
                    and self.now > c.thoi_gian_khoa_cong
                    and k not in self.grant
                    for k, c in self.columns.items()
                )
            )
        )

    def validate(self, cells):
        if not isinstance(cells, list) or not cells:
            raise GradeError("Chưa có điểm để lưu.", 400)
        seen = set()
        changes = []
        for cell in cells:
            if not isinstance(cell, dict):
                raise GradeError("Dữ liệu điểm không hợp lệ.", 400)
            sid = cell.get("ma_sinh_vien")
            cid = str(cell.get("cau_hinh", ""))
            if (
                not isinstance(sid, str)
                or sid not in self.students
                or cid not in self.columns
            ):
                raise GradeError(
                    "Sinh viên hoặc cột điểm thành phần không thuộc lớp.", 400
                )
            if (sid, cid) in seen:
                raise GradeError(f"Trùng ô điểm của {sid}.", 400)
            seen.add((sid, cid))
            cfg = self.columns[cid]
            if rule(self.students[sid].ma_quy_che_dao_tao) != rule(
                cfg.ma_quy_che_dao_tao
            ):
                raise GradeError(
                    f"{sid} không thuộc quy chế của cột {cfg.ten_cot_diem}."
                )
            if not self.open_column(cfg):
                raise GradeError(
                    f"Cột {cfg.ten_cot_diem} đã khóa, chưa mở hoặc đang chờ duyệt."
                )
            old = self.scores.get((sid, cid))
            if "diem_cu" in cell and cell["diem_cu"] != old:
                raise GradeError(f"Điểm của {sid} đã thay đổi. Hãy tải lại.")
            try:
                score = check_grade(cell.get("diem"), cfg)
            except GradeError as exc:
                raise GradeError(f"{sid} · {cfg.ten_cot_diem} · {exc}", 400) from exc
            if old is not None and Decimal(old) == score:
                continue
            if self.approved(sid):
                raise GradeError(f"{sid} đã có điểm học phần được duyệt.")
            changes.append(
                {
                    "ma_sinh_vien": sid,
                    "cau_hinh": cid,
                    "diem": str(score),
                    "diem_cu": old,
                }
            )
        return changes

    def save_state(self, action):
        self.sheet.revision += 1
        self.sheet.save()
        AuditLog.objects.create(
            actor=self.actor, action=f"{action} · lớp {self.course.pk}"
        )

    def clear_draft(self):
        self.sheet.draft = []
        self.sheet.draft_by = None
        self.sheet.draft_at = None

    def _save_changes(self, changes):
        # Bulk operations skip pre_save. Every row belongs to this same locked
        # course and only its score can change, so check the semester once.
        from .semester_lock import guard

        marks = [DiemThanhPhan(
            sinh_vien_id=cell["ma_sinh_vien"], lop_hp=self.course,
            cau_hinh_id=cell["cau_hinh"], diem=cell["diem"],
        ) for cell in changes]
        guard(DiemThanhPhan, marks[0], using=self.course._state.db or "default")
        DiemThanhPhan.objects.bulk_create(
            marks, update_conflicts=True, update_fields=["diem"],
            unique_fields=["sinh_vien", "lop_hp", "cau_hinh"],
        )
        # Resolve persisted keys even on SQLite builds without RETURNING.
        keys = {
            (sid, str(column)): pk
            for sid, column, pk in DiemThanhPhan.objects.filter(lop_hp=self.course)
            .values_list("sinh_vien_id", "cau_hinh_id", "pk")
        }
        LichSuDiemThanhPhan.objects.bulk_create([
            LichSuDiemThanhPhan(
                diem_thanh_phan_id=keys[cell["ma_sinh_vien"], str(cell["cau_hinh"])],
                diem_cu=cell["diem_cu"], diem_moi=cell["diem"], nguoi_sua=self.actor,
            ) for cell in changes
        ])

    @transaction.atomic
    def write(self, cells, *, draft=False, legacy=False):
        if legacy and self.draft:
            raise GradeError(
                "Lớp đang có bản nháp. Hãy tải lại và xử lý bản nháp trước."
            )
        changes = self.validate(cells)
        if draft:
            if not changes:
                raise GradeError("Không có thay đổi để lưu nháp.", 400)
            self.sheet.draft = changes
            self.sheet.draft_by = self.actor
            self.sheet.draft_at = self.now
            self.save_state(f"Lưu nháp {len(changes)} điểm thành phần")
            return {"updated": len(changes)}
        if changes:
            self._save_changes(changes)
        stale = set()
        for cell in changes:
            sid = cell["ma_sinh_vien"]
            if sid in self.totals and sid not in stale:
                total = self.totals[sid]
                total.chi_tiet_tinh_diem.setdefault("can_tong_hop_lai", "ThanhPhan")
                total.chi_tiet_tinh_diem["thay_doi_thanh_phan"] = True
                total.save(update_fields=["chi_tiet_tinh_diem"])
                from .results import record

                record(total, "Điểm thành phần thay đổi · Cần tổng hợp lại", self.actor)
                stale.add(sid)
        if changes or self.draft:
            self.clear_draft()
            self.save_state(f"Lưu {len(changes)} điểm thành phần")
        return {
            "status": "success",
            "updated": len(changes),
            "can_tong_hop_lai": len(stale),
        }

    def act(self, body):
        self.check_version(body.get("version"))
        action = body.get("action")
        if action in ("draft", "save"):
            return self.write(body.get("cells"), draft=action == "draft")
        if action == "discard" and self.draft:
            self.clear_draft()
            self.save_state("Bỏ bản nháp điểm thành phần")
        elif action == "seal":
            if self.sheet.sealed_at or self.pending or self.draft:
                raise GradeError("Lớp đã chốt, đang chờ mở khóa hoặc còn bản nháp.")
            if not self.students or not self.columns:
                raise GradeError("Chưa có sinh viên hoặc cột điểm thành phần.")
            rules = {
                rule(x)
                for x in CauHinhDiemHocPhan.objects.filter(
                    hoc_phan=self.course.hoc_phan
                ).values_list("ma_quy_che_dao_tao", flat=True)
            }
            for sid, student in self.students.items():
                if self.approved(sid):
                    continue
                code = rule(student.ma_quy_che_dao_tao)
                if not code or code not in rules:
                    raise GradeError(f"{sid} chưa có cấu hình quy chế phù hợp.")
                for key, c in self.columns.items():
                    if (
                        rule(c.ma_quy_che_dao_tao) == code
                        and (sid, key) not in self.scores
                    ):
                        raise GradeError(f"{sid} chưa có điểm {c.ten_cot_diem}.")
            self.sheet.sealed_at = self.now
            self.sheet.sealed_by = self.actor
            self.sheet.reopened_by_request = None
            self.save_state("Chốt điểm thành phần")
        elif action == "request":
            if not self.can_request():
                raise GradeError(
                    "Không có bảng điểm cần mở hoặc yêu cầu đang chờ duyệt."
                )
            reason = note(body.get("reason"))
            self.save_state("Yêu cầu mở khóa điểm thành phần")
            ComponentUnlock.objects.create(
                sheet=self.sheet,
                requested_by=self.actor,
                reason=reason,
                columns=[
                    k
                    for k, c in self.columns.items()
                    if c.thoi_gian_khoa_cong and c.thoi_gian_khoa_cong < self.now
                ],
            )
        else:
            raise GradeError("Thao tác không hợp lệ.", 400)
        return {"status": "success"}
