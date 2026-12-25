"""Course results. Call mutations inside the caller's transaction with the total locked."""

from decimal import Decimal

from django.utils import timezone

from ..models import (
    AuditLog,
    CauHinhDiemHocPhan,
    ComponentSheet,
    DiemThanhPhan,
    GradeAdjustment,
    GradePublication,
    GradeVersion,
    LichSuDiemThanhPhan,
    LopHocPhanSinhVien,
)
from .catalog import eligible_enrollments
from .component_grades import GradeError, check_grade, note
from .regulation_codes import normalize_regulation_code as rule
from .result_calc import _grade_inputs, calculate

OPEN = ("PENDING", "BLOCKED")


def snapshot(row):
    return {
        "score": str(row.diem_tong_ket),
        "grade": row.xep_loai_diem,
        "detail": row.chi_tiet_tinh_diem,
        "rule": row.ma_quy_che_dao_tao,
        "status": row.trang_thai,
    }


def record(row, event, user):
    return GradeVersion.objects.create(
        total=row, snapshot=snapshot(row), event=event, actor=user
    )


def compute(row, edit=None, appeal=False):
    student, course = row.sinh_vien, row.lop_hp
    if not LopHocPhanSinhVien.objects.filter(lop_hp=course, sinh_vien=student).exists():
        raise GradeError("Sinh viên không còn trong danh sách lớp.")
    code = rule(student.ma_quy_che_dao_tao)
    configs = [
        c
        for c in CauHinhDiemHocPhan.objects.select_for_update()
        .filter(hoc_phan=course.hoc_phan)
        .order_by("pk")
        if rule(c.ma_quy_che_dao_tao) == code
    ]
    columns = {str(c.pk): c for c in configs if c.loai_diem == "ThanhPhan"}
    sheet = ComponentSheet.objects.select_for_update().filter(course=course).first()
    if columns and (
        not sheet
        or not sheet.sealed_at
        or sheet.requests.filter(status="PENDING").exists()
    ):
        raise GradeError("Cần chốt bảng thành phần và xử lý mở khóa trước.")
    attempts, scores = _grade_inputs(course)

    def result():
        _, score, grade, detail = calculate(
            student, course, code, configs, attempts, scores
        )
        return {
            "score": str(score),
            "grade": grade,
            "detail": detail,
            "rule": code,
            "status": row.trang_thai,
        }

    current = result()
    before = snapshot(row)
    if appeal:

        def unchanged(data):
            detail = data["detail"]
            return (
                data["rule"],
                detail.get("hinh_thuc_xep_loai"),
                [
                    {
                        k: v
                        for k, v in item.items()
                        if item["loai_diem"] != "CuoiKy"
                        or k not in ("diem", "diem_quy_doi_thang_10")
                    }
                    for item in detail.get("chi_tiet", [])
                ],
            )

        if unchanged(before) != unchanged(current) or before["detail"].get(
            "can_tong_hop_lai"
        ):
            raise GradeError("Cần đối chiếu lại quy chế, cấu hình và điểm thành phần.")
    elif before != current:
        raise GradeError(
            "Dữ liệu nguồn khác bản đã duyệt. Cần đối chiếu trước khi tiếp tục."
        )
    if edit is None:
        return current
    cfg = columns.get(str(edit.get("column")))
    if not cfg:
        raise GradeError(
            "Chỉ được đề nghị sửa cột thành phần thuộc quy chế hiện tại.", 400
        )
    value = check_grade(edit.get("value"), cfg)
    key = (student.pk, cfg.pk)
    if scores[key] == value:
        raise GradeError("Điểm mới trùng điểm cũ.", 400)
    scores[key] = value.quantize(Decimal("0.0001"))
    return dict(result(), column=cfg.pk, value=str(value))


def apply_total(row, data, actor, event):
    row.diem_tong_ket = Decimal(data["score"])
    row.xep_loai_diem = data["grade"]
    row.chi_tiet_tinh_diem = data["detail"]
    row.ngay_tong_hop = timezone.now()
    if row.trang_thai == "DaDuyet":
        row.nguoi_duyet = actor
        row.ngay_duyet = row.ngay_tong_hop
    row.save()
    record(row, event, actor)


def after_appeal(row, appeal, actor):
    version = row.versions.first() or record(
        row, "Trước phúc khảo", row.nguoi_duyet or row.nguoi_tong_hop
    )
    version.changes.filter(status__in=OPEN).update(
        status="SUPERSEDED",
        note="Điểm thi thay đổi sau phúc khảo",
        reviewed_at=timezone.now(),
    )
    reason = f"Phúc khảo {appeal.pk}"
    try:
        data = compute(row, appeal=True)
        problem = ""
    except GradeError as exc:
        data = {}
        problem = str(exc)
    if row.trang_thai == "ChoDuyet":
        if problem:
            row.chi_tiet_tinh_diem = {
                **row.chi_tiet_tinh_diem,
                "can_tong_hop_lai": appeal.pk,
            }
            row.ngay_tong_hop = timezone.now()
            row.save(update_fields=["chi_tiet_tinh_diem", "ngay_tong_hop"])
            record(row, "Cần tổng hợp lại · " + reason, actor)
        else:
            apply_total(row, data, actor, reason)
    else:
        GradeAdjustment.objects.create(
            base=version,
            appeal=appeal,
            proposed=data,
            reason=reason,
            status="BLOCKED" if problem else "PENDING",
            note=problem,
        )
    if actor:
        AuditLog.objects.create(
            actor=actor,
            action=f"{reason} · bảng điểm {row.pk} · {problem or 'Đã tính lại, chờ duyệt'}",
        )


def change_result(row, user, params):
    action = params.get("action")
    version = row.versions.first()
    if (
        row.trang_thai != "DaDuyet"
        or not version
        or version.pk != params.get("version")
        or version.snapshot != snapshot(row)
    ):
        raise GradeError("Chưa được duyệt hoặc phiên bản đã thay đổi. Hãy tải lại.")
    pending = version.changes.select_for_update().filter(status__in=OPEN).first()
    if action == "request":
        if pending:
            raise GradeError("Đã có yêu cầu cần xử lý.")
        GradeAdjustment.objects.create(
            base=version,
            requested_by=user,
            reason=note(params.get("reason")),
            proposed=compute(row, params),
        )
    elif action == "publish":
        if pending or hasattr(version, "publication"):
            raise GradeError("Đang có yêu cầu điều chỉnh hoặc phiên bản đã công bố.")
        eligible, _, block = eligible_enrollments(row.lop_hp, with_review=True)
        if block or not eligible.filter(sinh_vien_id=row.sinh_vien_id).exists():
            raise GradeError(
                block
                or "Sinh viên ngoài danh sách đủ điều kiện. Cần đối chiếu trước khi công bố."
            )
        compute(row)
        GradePublication.objects.create(
            version=version,
            published_by=user,
            payload={
                "version": version.pk,
                "course": row.lop_hp_id,
                "student": row.sinh_vien_id,
                "year": row.lop_hp.nam_hoc,
                "semester": row.lop_hp.hoc_ky,
                "score": version.snapshot["score"],
                "grade": row.xep_loai_diem,
                "rule": row.ma_quy_che_dao_tao,
            },
        )
    else:
        if not pending or params.get("change") != pending.pk:
            raise GradeError("Yêu cầu không còn hiệu lực. Hãy tải lại.")
        if action == "retry" and pending.status == "BLOCKED":
            data = compute(row, appeal=True)
            pending.status = "SUPERSEDED"
            pending.save(update_fields=["status"])
            GradeAdjustment.objects.create(
                base=version,
                appeal=pending.appeal,
                reason=pending.reason,
                proposed=data,
            )
        elif action in ("reject", "approve") and pending.status == "PENDING":
            pending.reviewed_by = user
            pending.reviewed_at = timezone.now()
            if action == "reject":
                pending.note = note(params.get("note"))
                pending.status = "BLOCKED" if pending.appeal_id else "REJECTED"
            else:
                data = compute(
                    row,
                    None if pending.appeal_id else pending.proposed,
                    appeal=bool(pending.appeal_id),
                )
                if data != pending.proposed:
                    raise GradeError(
                        "Điểm tính lại khác đề nghị. Trả lại để đối chiếu."
                    )
                if not pending.appeal_id:
                    mark = DiemThanhPhan.objects.select_for_update().get(
                        lop_hp=row.lop_hp,
                        sinh_vien=row.sinh_vien,
                        cau_hinh_id=data["column"],
                    )
                    value = Decimal(data["value"])
                    LichSuDiemThanhPhan.objects.create(
                        diem_thanh_phan=mark,
                        diem_cu=mark.diem,
                        diem_moi=value,
                        nguoi_sua=user,
                    )
                    mark.diem = value
                    mark.save(update_fields=["diem"])
                    sheet = ComponentSheet.objects.get(course=row.lop_hp)
                    sheet.revision += 1
                    sheet.save(update_fields=["revision"])
                apply_total(row, data, user, f"Duyệt điều chỉnh #{pending.pk}")
                pending.status = "APPROVED"
            pending.save()
        else:
            raise GradeError("Thao tác không hợp lệ.", 400)
    AuditLog.objects.create(
        actor=user, action=f"Bảng điểm {row.pk} · phiên bản {version.pk} · {action}"
    )
