"""Build both printable and Excel reports from current effective assignments."""

from django.http import HttpResponse
from openpyxl import Workbook
from openpyxl.styles import Font
from rest_framework.response import Response
from decimal import Decimal
from types import SimpleNamespace


def firestore_assignments(params=None):
    from ..models import PhanCongCoiThi, GiangVien, LichThi, CaThi, KyThi, Khoa, BoMon
    from .firestore_repository import FirestoreRepository

    assignments = FirestoreRepository(PhanCongCoiThi).list(filters={'trang_thai': 'HieuLuc'})
    params = params or {}
    if not assignments:
        return
    schedules = FirestoreRepository(LichThi).get_many(row['lich_thi_id'] for row in assignments)
    shifts = FirestoreRepository(CaThi).get_many(row['ca_thi_id'] for row in schedules.values())
    def exam_key(row):
        return shifts[schedules[row['lich_thi_id']]['ca_thi_id']]['ky_thi_id']
    if params.get('ma_ky_thi'):
        assignments = [row for row in assignments if exam_key(row) == params['ma_ky_thi']]
    exams = FirestoreRepository(KyThi).get_many(exam_key(row) for row in assignments)
    if params.get('hoc_ky'):
        assignments = [row for row in assignments if exams[exam_key(row)]['hoc_ky'] == params['hoc_ky']]
    if not assignments:
        return
    lecturers = FirestoreRepository(GiangVien).get_many(row['can_bo_id'] for row in assignments)
    search = params.get('q', '').strip().lower()
    if search:
        assignments = [row for row in assignments if search in
                       f"{row['can_bo_id']} {lecturers[row['can_bo_id']]['ho_ten']}".lower()]
        lecturers = {r['can_bo_id']: lecturers[r['can_bo_id']] for r in assignments}
    if not assignments:
        return
    from django.conf import settings
    if settings.FIREBASE_NATIVE_INVIGILATION:
        from .firestore_invigilation import overlay_confirmations
        overlay_confirmations(assignments)
    departments = FirestoreRepository(BoMon).get_many(row.get('bo_mon_id') for row in lecturers.values())
    faculties = FirestoreRepository(Khoa).get_many([row.get('khoa_id') for row in lecturers.values()] + [row.get('khoa_id') for row in departments.values()])
    for assignment in sorted(assignments, key=lambda row: row['_source_pk']):
        lecturer = lecturers[assignment['can_bo_id']]
        exam = exams[exam_key(assignment)]
        faculty_id = departments[lecturer['bo_mon_id']]['khoa_id'] if lecturer.get('bo_mon_id') else lecturer.get('khoa_id')
        faculty = faculties[faculty_id] if faculty_id else {}
        yield SimpleNamespace(
            can_bo=SimpleNamespace(pk=lecturer['_source_pk'], ho_ten=lecturer['ho_ten'], effective_khoa_id=faculty_id,
                                   effective_khoa=SimpleNamespace(ten_khoa=faculty.get('ten_khoa', ''))),
            lich_thi=SimpleNamespace(ky_thi=SimpleNamespace(pk=exam['_source_pk'], hoc_ky=exam['hoc_ky'], ten_ky_thi=exam['ten_ky_thi'])),
            actual_hours=Decimal(str(assignment['actual_hours'])), is_confirmed=assignment['is_confirmed'],
        )


def build_report(assignments, params):
    headers = {"Cache-Control": "private, no-store"}
    output = params.get("output")
    allowed = {"output", "hoc_ky", "ma_ky_thi", "khoa", "q"}
    if (
        output not in ("xlsx", "print")
        or set(params) - allowed
        or any(len(params.getlist(key)) != 1 for key in params)
    ):
        return Response({"error": "Bộ lọc hoặc định dạng không hợp lệ."}, status=400)

    groups = {}
    search = params.get("q", "").strip().lower()
    for pc in assignments.iterator() if hasattr(assignments, 'iterator') else assignments:
        exam = pc.lich_thi.ky_thi
        gv = pc.can_bo
        faculty = gv.effective_khoa.ten_khoa if gv.effective_khoa_id else ""
        if (
            (params.get("hoc_ky") and params["hoc_ky"] != exam.hoc_ky)
            or (params.get("ma_ky_thi") and params["ma_ky_thi"] != exam.pk)
            or (params.get("khoa") and params["khoa"] != faculty)
            or search not in f"{gv.pk} {gv.ho_ten}".lower()
        ):
            continue
        if not pc.is_confirmed:
            return Response(
                {"error": "Còn ca chưa xác nhận. Vui lòng tải lại và đối chiếu."},
                status=409,
            )
        group = groups.setdefault(
            gv.pk,
            {
                "ma_gv": gv.pk,
                "ho_ten": gv.ho_ten,
                "khoa": faculty,
                "hoc_ky": {},
                "ky_thi": {},
                "ca_thi_count": 0,
                "tong_gio": 0,
            },
        )
        group["hoc_ky"][exam.hoc_ky] = None
        group["ky_thi"][exam.pk] = f"{exam.ten_ky_thi} ({exam.pk})"
        group["ca_thi_count"] += 1
        group["tong_gio"] += pc.actual_hours

    if not groups:
        return Response({"error": "Không có phân công phù hợp."}, status=409)
    rows = list(groups.values())
    for row in rows:
        row["hoc_ky"] = ", ".join(row["hoc_ky"])
        row["ky_thi"] = ", ".join(row["ky_thi"].values())
        row["tong_gio"] = float(row["tong_gio"])
    if output == "print":
        return Response({"rows": rows}, headers=headers)

    book = Workbook()
    sheet = book.active
    sheet.title = "TongHopGioCoiThi"
    sheet.freeze_panes = "A2"
    sheet.append(
        [
            "STT",
            "Mã Giảng viên",
            "Họ tên Cán bộ coi thi",
            "Đơn vị / Khoa",
            "Học kỳ",
            "Kỳ thi",
            "Số ca thi",
            "Tổng số giờ coi thi",
        ]
    )
    for cell, width in zip(sheet[1], (8, 20, 34, 32, 20, 52, 14, 24), strict=True):
        cell.font = Font(bold=True)
        sheet.column_dimensions[cell.column_letter].width = width
    for index, row in enumerate(rows, 1):
        sheet.append(
            [
                index,
                row["ma_gv"],
                row["ho_ten"],
                row["khoa"],
                row["hoc_ky"],
                row["ky_thi"],
                row["ca_thi_count"],
                row["tong_gio"],
            ]
        )
        for column in range(2, 7):
            sheet.cell(index + 1, column).data_type = "s"
        sheet.cell(index + 1, 8).number_format = "0.00"
    sheet.auto_filter.ref = sheet.dimensions
    response = HttpResponse(
        content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers=headers,
    )
    response["Content-Disposition"] = (
        'attachment; filename="TongHopGioCoiThi_VNUK.xlsx"'
    )
    book.save(response)
    return response
