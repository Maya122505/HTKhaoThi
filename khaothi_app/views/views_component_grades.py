from threading import Lock
from django.db import connection, transaction
from django.conf import settings
from django.utils import timezone
from rest_framework.response import Response

from ..models import (
    AuditLog,
    BangDiemHocPhan,
    ComponentSheet,
    ComponentUnlock,
    DiemThanhPhan,
    HocPhan,
    LichSuDiemThanhPhan,
    LopHocPhan,
    User,
)
from ..services.component_grades import GradeBook, GradeError, note
from ..services.firestore_repository import FirestoreRepository
from .views_common import RoleAPIView, apply_native_plan


_sheet_writer = Lock()


class GradeSheetAPI(RoleAPIView):
    required_roles = ("gv",)

    def post(self, request):
        data = request.data
        if not isinstance(data, dict):
            return Response({"error": "Cần dữ liệu bảng điểm."}, status=400)
        # SQLite admits one writer. Queue local contenders before BEGIN IMMEDIATE
        # instead of tying up many connections retrying the same database lock.
        # Existing transactions must never wait on a worker waiting for their lock.
        if (connection.vendor == "sqlite" and data.get("action") in ("save", "seal", "draft")
                and not connection.in_atomic_block and not settings.FIREBASE_NATIVE_COMPONENT_GRADES):
            with _sheet_writer:
                return self._apply_sheet(request, data)
        return self._apply_sheet(request, data)

    @transaction.atomic
    def _apply_sheet(self, request, data):
        course = (
            LopHocPhan.objects.select_for_update()
            .filter(pk=data.get("lop_hp"), giang_vien__user=request.user)
            .first()
        )
        if not course:
            return Response({"error": "Không tìm thấy lớp được phân công."}, status=404)
        try:
            if data.get("action") == "preview":
                book = GradeBook(course, request.user, locking=True)
                from ..services.component_excel import preview_marks

                book.check_version(data.get("version"))
                if book.draft or book.pending or book.sheet.sealed_at:
                    raise GradeError(
                        "Hãy xử lý bản nháp hoặc mở khóa trước khi nhập Excel."
                    )
                return Response(preview_marks(book, request.FILES.get("file")))

            def _apply():
                return GradeBook(course, request.user, locking=True).act(data)

            if settings.FIREBASE_NATIVE_COMPONENT_GRADES:
                def _tracked():
                    specs = [(ComponentSheet, {"course_id": course.pk})]
                    sheet_ids = list(
                        ComponentSheet.objects.filter(course_id=course.pk).values_list("pk", flat=True)
                    )
                    for sid in sheet_ids:
                        specs.append((ComponentUnlock, {"sheet_id": sid}))
                    specs.append((DiemThanhPhan, {"lop_hp_id": course.pk}))
                    mark_ids = list(
                        DiemThanhPhan.objects.filter(lop_hp_id=course.pk).values_list("pk", flat=True)
                    )
                    for mid in mark_ids:
                        specs.append((LichSuDiemThanhPhan, {"diem_thanh_phan_id": mid}))
                    specs.append((BangDiemHocPhan, {"lop_hp_id": course.pk}))
                    return specs

                _, payload = apply_native_plan(
                    f"component_grade_{data.get('action') or 'act'}",
                    request.user,
                    tracked=_tracked,
                    execute=_apply,
                )
                return Response(payload)
            return Response(_apply())
        except GradeError as exc:
            transaction.set_rollback(True)
            return Response({"error": str(exc)}, status=exc.status)

    def get(self, request):
        from ..services.component_excel import export_marks

        course = LopHocPhan.objects.filter(
            pk=request.query_params.get("lop_hp"), giang_vien__user=request.user
        ).first()
        if not course:
            return Response({"error": "Không tìm thấy lớp được phân công."}, status=404)
        book = GradeBook.from_firestore(course, request.user) if settings.FIREBASE_READS else GradeBook(course, request.user)
        if not book.columns or not book.students:
            return Response(
                {"error": "Chưa có cột điểm hoặc danh sách sinh viên."}, status=409
            )
        return export_marks(book)


class UnlockReviewAPI(RoleAPIView):
    required_roles = ("ldp",)

    def get(self, request):
        if settings.FIREBASE_READS:
            requests = FirestoreRepository(ComponentUnlock).list(filters={'status': 'PENDING'})
            sheets = {row['_source_pk']: row for row in FirestoreRepository(ComponentSheet).list()}
            courses = {row['_source_pk']: row for row in FirestoreRepository(LopHocPhan).list()}
            subjects = {row['_source_pk']: row for row in FirestoreRepository(HocPhan).list()}
            users = {row['_source_pk']: row for row in FirestoreRepository(User).list()}
            result = []
            for row in sorted(requests, key=lambda item: item['_source_pk'], reverse=True):
                course = courses[sheets[row['sheet_id']]['course_id']]
                user = users[row['requested_by_id']]
                result.append({'id': row['_source_pk'], 'lop_hp': course['_source_pk'],
                               'hoc_phan': subjects[course['hoc_phan_id']]['ten_hoc_phan'],
                               'gv': user['full_name'] or user['username'], 'reason': row['reason'],
                               'time': row['requested_at'], 'expired': len(row['columns'])})
            return Response(result, headers={'Cache-Control': 'private, no-store'})
        rows = ComponentUnlock.objects.filter(status="PENDING").select_related(
            "requested_by", "sheet__course__hoc_phan"
        )
        return Response(
            [
                {
                    "id": r.pk,
                    "lop_hp": r.sheet.course_id,
                    "hoc_phan": r.sheet.course.hoc_phan.ten_hoc_phan,
                    "gv": r.requested_by.full_name or r.requested_by.username,
                    "reason": r.reason,
                    "time": r.requested_at,
                    "expired": len(r.columns),
                }
                for r in rows
            ],
            headers={"Cache-Control": "private, no-store"},
        )

    @transaction.atomic
    def post(self, request):
        data = request.data
        if (
            not isinstance(data, dict)
            or type(data.get("id")) is not int
            or not 0 < data["id"] < 2**63
            or data.get("decision") not in ("APPROVED", "REJECTED")
        ):
            return Response({"error": "Quyết định không hợp lệ."}, status=400)
        if not isinstance(data.get("password"), str) or not request.user.check_password(
            data["password"]
        ):
            return Response({"error": "Mật khẩu xác nhận không đúng."}, status=401)
        try:
            reason = note(data.get("note"))
        except GradeError as exc:
            return Response({"error": str(exc)}, status=exc.status)
        course = (
            LopHocPhan.objects.select_for_update()
            .filter(component_sheet__requests__pk=data["id"])
            .first()
        )
        if not course:
            return Response({"error": "Không tìm thấy yêu cầu."}, status=404)
        sheet = ComponentSheet.objects.select_for_update().get(course=course)
        item = ComponentUnlock.objects.select_for_update().get(pk=data["id"])
        if item.status != "PENDING":
            return Response({"error": "Yêu cầu đã được xử lý."}, status=409)
        if item.requested_by_id == request.user.pk:
            return Response({"error": "Không được tự duyệt yêu cầu."}, status=403)
        if data["decision"] == "APPROVED":
            if (
                not course.giang_vien_id
                or course.giang_vien.user_id != item.requested_by_id
            ):
                return Response(
                    {
                        "error": "Giảng viên phụ trách đã đổi. Từ chối yêu cầu cũ để lập lại."
                    },
                    status=409,
                )

        def _apply():
            cur_sheet = ComponentSheet.objects.select_for_update().get(pk=sheet.pk)
            cur_item = ComponentUnlock.objects.select_for_update().get(pk=item.pk)
            if data["decision"] == "APPROVED":
                cur_sheet.sealed_at = None
                cur_sheet.sealed_by = None
                cur_sheet.reopened_by_request = cur_item
            cur_sheet.revision += 1
            cur_sheet.save()
            cur_item.status = data["decision"]
            cur_item.reviewed_at = timezone.now()
            cur_item.reviewed_by = request.user
            cur_item.decision_note = reason
            cur_item.save()
            AuditLog.objects.create(
                actor=request.user,
                action=f"Mở khóa điểm thành phần lớp {course.pk} · #{cur_item.pk} · {cur_item.status}",
            )
            return {"status": cur_item.status}

        if settings.FIREBASE_NATIVE_COMPONENT_GRADES:
            _, payload = apply_native_plan(
                "component_unlock_review",
                request.user,
                tracked=[
                    (ComponentSheet, {"pk": sheet.pk}),
                    (ComponentUnlock, {"pk": item.pk}),
                ],
                execute=_apply,
            )
            return Response(payload)
        return Response(_apply())
