from decimal import ROUND_HALF_UP, Decimal

from ..models import DanhSachThiSinh, DiemThanhPhan
from .component_grades import GradeError


def _grade_inputs(lop):
    attempts = {}
    rows = (
        DanhSachThiSinh.objects.filter(lich_thi__lop_hp=lop)
        .select_related("ho_so_vang_thi", "ho_so_vang_thi_goc")
        .order_by("-lich_thi__ca_thi__ngay_thi")
    )
    for row in rows:
        attempts.setdefault(row.sinh_vien_id, []).append(row)
    scores = {
        (sid, cid): value
        for sid, cid, value in DiemThanhPhan.objects.filter(lop_hp=lop).values_list(
            "sinh_vien_id", "cau_hinh_id", "diem"
        )
    }
    return attempts, scores


def firestore_grade_inputs(lop, marks):
    from ..models import LichThi, CaThi, HoSoVangThi
    from .firestore_repository import FirestoreRepository, model_from_record

    schedules = FirestoreRepository(LichThi).list(filters={'lop_hp_id': lop.pk})
    shifts = FirestoreRepository(CaThi).get_many(row['ca_thi_id'] for row in schedules)
    schedules.sort(key=lambda row: shifts[row['ca_thi_id']].get('ngay_thi') or '', reverse=True)
    attempts = {}
    roster = FirestoreRepository(DanhSachThiSinh)
    cases = FirestoreRepository(HoSoVangThi)
    all_rows = roster.related('lich_thi_id', [row['_source_pk'] for row in schedules])
    roster_ids = [row['_source_pk'] for row in all_rows]
    absences = {row['danh_sach_thi_sinh_id']: row for row in cases.related('danh_sach_thi_sinh_id', roster_ids)}
    originals = {row['thi_sinh_thay_the_id']: row for row in cases.related('thi_sinh_thay_the_id', roster_ids)}
    by_schedule = {}
    for row in all_rows:
        by_schedule.setdefault(row['lich_thi_id'], []).append(row)
    for schedule in schedules:
        for row in by_schedule.get(schedule['_source_pk'], []):
            item = model_from_record(DanhSachThiSinh, row)
            absence = absences.get(item.pk)
            original = originals.get(item.pk)
            DanhSachThiSinh._meta.get_field('ho_so_vang_thi').set_cached_value(item, model_from_record(HoSoVangThi, absence) if absence else None)
            DanhSachThiSinh._meta.get_field('ho_so_vang_thi_goc').set_cached_value(item, model_from_record(HoSoVangThi, original) if original else None)
            attempts.setdefault(item.sinh_vien_id, []).append(item)
    return attempts, {(mark.sinh_vien_id, mark.cau_hinh_id): mark.diem for mark in marks}


def _resolved_exam_grade(rows):
    by_id = {row.pk: row for row in rows}
    grades, unresolved, absence_zero = [], False, False
    for row in rows:
        if row.diem_cuoi_cung is not None:
            grades.append(row.diem_cuoi_cung)
        elif row.trang_thai_diem_danh == "Vang":
            case = getattr(row, "ho_so_vang_thi", None)
            replacement = by_id.get(case.thi_sinh_thay_the_id) if case else None
            if (
                case
                and case.trang_thai == "DaBoTriDotKhac"
                and replacement
                and replacement.pk != row.pk
                and replacement.lich_thi_id == case.lich_thi_thay_the_id
            ):
                # The replacement is evaluated separately in this same student and class.
                continue
            if case and case.trang_thai in ("ChoDuyet", "ChapNhan"):
                unresolved = True
            elif case and case.trang_thai == "TuChoi":
                grades.append(Decimal(0))
                absence_zero = True
            else:
                # A missing case is not evidence that the absence was unjustified.
                unresolved = True
        elif getattr(row, "ho_so_vang_thi_goc", None):
            unresolved = True
        else:
            unresolved = True
    if unresolved or len(grades) != 1:
        return None, ("ChoXetLyDo" if unresolved else "ChuaCoDiem"), rows
    return grades[0], ("VangKhongDuocChapNhan" if absence_zero else "DaCoDiem"), rows


def calculate(student, lop, rule_code, student_configs, attempts, scores):
    if not rule_code or not student_configs:
        raise GradeError(
            f"Sinh viên {student.pk} chưa có mã quy chế hoặc cấu hình đánh giá tương ứng."
        )
    if any(
        item.thang_diem_toi_da <= 0 or item.trong_so <= 0 for item in student_configs
    ):
        raise GradeError("Thang điểm và trọng số phải lớn hơn 0.")
    if sum((item.trong_so for item in student_configs), Decimal(0)) != Decimal(100):
        raise GradeError(
            f"Cấu hình học phần theo quy chế {rule_code} chưa có tổng trọng số 100%."
        )
    final_configs = [item for item in student_configs if item.loai_diem == "CuoiKy"]
    if len(final_configs) != 1:
        raise GradeError(
            f"Cấu hình theo quy chế {rule_code} cần đúng một cột điểm cuối kỳ."
        )
    if final_configs[0].thang_diem_toi_da != Decimal(10):
        raise GradeError(
            "Cột điểm cuối kỳ lấy từ hệ thống chấm thi hiện lưu theo thang 10; cấu hình thang tối đa của cột này phải là 10."
        )
    if rule_code == "TT56/2026" and final_configs[0].trong_so < Decimal(50):
        raise GradeError(
            "Cột điểm cuối kỳ theo TT56/2026 phải có trọng số tối thiểu 50%."
        )
    score_snapshot = []
    total = Decimal(0)
    for cfg in student_configs:
        if cfg.loai_diem == "CuoiKy":
            score, state, _ = _resolved_exam_grade(attempts.get(student.pk, []))
            if score is None:
                raise GradeError(
                    f"Sinh viên {student.pk}: chưa xác định được điểm cuối kỳ ({state})."
                )
            source = "diem_thi_da_doi_soat_hoac_vang_khong_duoc_chap_nhan"
        else:
            score = scores.get((student.pk, cfg.pk))
            if score is None:
                raise GradeError(
                    f"Sinh viên {student.pk} còn thiếu điểm cột {cfg.ten_cot_diem}."
                )
            source = "diem_thanh_phan"
        if score < 0 or score > cfg.thang_diem_toi_da:
            raise GradeError(
                f"Điểm cột {cfg.ten_cot_diem} của sinh viên {student.pk} vượt thang điểm đã cấu hình."
            )
        normalized_score = score * Decimal(10) / cfg.thang_diem_toi_da
        total += normalized_score * cfg.trong_so / Decimal(100)
        score_snapshot.append(
            {
                "cau_hinh_id": cfg.pk,
                "ten_cot_diem": cfg.ten_cot_diem,
                "loai_diem": cfg.loai_diem,
                "diem": str(score),
                "thang_diem_toi_da": str(cfg.thang_diem_toi_da),
                "diem_quy_doi_thang_10": str(normalized_score),
                "trong_so": str(cfg.trong_so),
                "danh_gia_tu_xa": cfg.danh_gia_tu_xa,
                "nguon": source,
            }
        )
    total = total.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    classification = ""
    grade_type = ""
    if rule_code == "TT56/2026":
        grade_types = {item.hinh_thuc_xep_loai for item in student_configs}
        thesis_flags = {item.la_do_an_khoa_luan for item in student_configs}
        if len(grade_types) != 1 or len(thesis_flags) != 1:
            raise GradeError(
                f"Cấu hình theo quy chế {rule_code} chưa thống nhất loại học phần/xếp loại."
            )
        grade_type = next(iter(grade_types))
        if grade_type == "TheoMuc":
            classification = (
                "A"
                if total >= Decimal("8.50")
                else "B"
                if total >= Decimal("7.00")
                else "C"
                if total >= Decimal("5.50")
                else "D"
                if total >= Decimal("4.00")
                else "F"
            )
        elif grade_type == "ChiDat":
            classification = "P" if total >= Decimal("5.00") else "KhongDat"
        else:
            raise GradeError(
                f"Học phần {lop.hoc_phan_id}, quy chế {rule_code}, chưa được cấu hình hình thức xếp loại theo TT56/2026."
            )
    return (
        student,
        total,
        classification,
        {
            "ma_quy_che_dao_tao": rule_code,
            "hinh_thuc_xep_loai": grade_type if rule_code == "TT56/2026" else "",
            "chi_tiet": score_snapshot,
            "xep_loai_diem": classification,
        },
    )
