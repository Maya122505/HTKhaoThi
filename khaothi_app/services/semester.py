"""Reconcile one academic term. Keep each closure as a separate snapshot."""

import json
from hashlib import sha256

from django.db.models import OuterRef, Q, Subquery

from .. import models as m
from .component_grades import GradeError
from .eligibility import decisions
from .regulation_codes import normalize_regulation_code
from .result_calc import calculate
from .results import OPEN, snapshot
from .scheduling import semester_code


def digest(data):
    return sha256(
        json.dumps(data, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def report(year, term, locking=False):
    courses = m.LopHocPhan.objects.filter(nam_hoc=year).order_by("pk")
    if locking:
        courses = courses.select_for_update()
    names = {
        c.pk: c.hoc_phan.ten_hoc_phan
        for c in courses.select_related("hoc_phan")
        if semester_code(c.hoc_ky) == term
    }
    if not names:
        return None
    keys = list(names)
    blocks, warnings = [], []
    checks = decisions(keys)
    counts = dict.fromkeys(keys, 0)
    enrolled = {}
    for e in m.LopHocPhanSinhVien.objects.filter(lop_hp_id__in=keys).order_by("pk"):
        k = e.lop_hp_id
        counts[k] += 1
        enrolled[k, e.sinh_vien_id] = (
            e.sinh_vien_id in checks[k][0] if k in checks else e.is_eligible
        )
    for k in keys:
        if not counts[k]:
            blocks.append(f"{k} · Chưa có ghi danh")
        if k in checks and checks[k][1]:
            blocks.append(f"{k} · {checks[k][1]}")
    for k in (
        m.ComponentSheet.objects.filter(course_id__in=keys)
        .filter(Q(sealed_at=None) | Q(requests__status="PENDING"))
        .order_by("course_id")
        .values_list("course_id", flat=True)
        .distinct()
    ):
        blocks.append(f"{k} · Bảng thành phần đang mở hoặc chờ mở khóa")
    latest = m.GradeVersion.objects.filter(total_id=OuterRef("pk")).order_by("-pk")
    totals = (
        m.BangDiemHocPhan.objects.filter(lop_hp_id__in=keys)
        .annotate(current=Subquery(latest.values("pk")[:1]))
        .order_by("pk")
    )
    versions = {
        v.pk: v
        for v in m.GradeVersion.objects.filter(
            pk__in=totals.values("current")
        ).select_related("publication")
    }
    pending = set(
        m.GradeAdjustment.objects.filter(
            base_id__in=versions, status__in=OPEN
        ).values_list("base_id", flat=True)
    )
    # Batch by course so identical student IDs in different courses never share marks.
    exams = list(
        m.DanhSachThiSinh.objects.filter(lich_thi__lop_hp_id__in=keys)
        .select_related("lich_thi", "ho_so_vang_thi", "ho_so_vang_thi_goc")
        .order_by("pk")
    )
    attempts_by_course = {k: {} for k in keys}
    marks = {k: {} for k in keys}
    configs = {}
    for exam in exams:
        attempts_by_course[exam.lich_thi.lop_hp_id].setdefault(
            exam.sinh_vien_id, []
        ).append(exam)
    for mark in m.DiemThanhPhan.objects.filter(lop_hp_id__in=keys):
        marks[mark.lop_hp_id][mark.sinh_vien_id, mark.cau_hinh_id] = mark.diem
    for cfg in (
        m.CauHinhDiemHocPhan.objects.filter(hoc_phan__lop_hoc_phan__pk__in=keys)
        .distinct()
        .order_by("pk")
    ):
        configs.setdefault(
            (cfg.hoc_phan_id, normalize_regulation_code(cfg.ma_quy_che_dao_tao)), []
        ).append(cfg)
    results = []
    graded = set()
    passed = failed = approved = published = 0
    for row in totals.select_related("lop_hp", "sinh_vien"):
        key = row.lop_hp_id, row.sinh_vien_id
        label = " · ".join(key)
        graded.add(key)
        v = versions.get(row.current)
        pub = getattr(v, "publication", None)
        data = snapshot(row)
        results.append(
            dict(
                course=key[0],
                student=key[1],
                version=row.current,
                publication=pub.pk if pub else None,
                **data,
            )
        )
        if key not in enrolled:
            blocks.append(label + " · Điểm ngoài danh sách")
            continue
        if not enrolled[key]:
            blocks.append(label + " · Điểm ngoài danh sách đủ điều kiện thi")
        if data["detail"].get("can_tong_hop_lai"):
            blocks.append(label + " · Cần tổng hợp lại")
            continue
        if row.trang_thai != "DaDuyet":
            blocks.append(label + " · Chờ duyệt điểm")
            continue
        approved += 1
        if not v or v.snapshot != data:
            blocks.append(label + " · Thiếu hoặc lệch phiên bản")
        code = normalize_regulation_code(row.sinh_vien.ma_quy_che_dao_tao)
        try:
            _, score, grade, detail = calculate(
                row.sinh_vien,
                row.lop_hp,
                code,
                configs.get((row.lop_hp.hoc_phan_id, code), []),
                attempts_by_course[key[0]],
                marks[key[0]],
            )
            if (score, grade, detail, code) != (
                row.diem_tong_ket,
                row.xep_loai_diem,
                data["detail"],
                data["rule"],
            ):
                blocks.append(label + " · Kết quả khác dữ liệu nguồn")
        except GradeError as exc:
            blocks.append(label + " · " + str(exc))
        if row.current in pending:
            blocks.append(label + " · Điều chỉnh chưa xong")
        if pub:
            published += 1
        else:
            warnings.append(label + " · Chưa công bố kết quả")
        if row.xep_loai_diem in ("A", "B", "C", "D", "P"):
            passed += 1
        elif row.xep_loai_diem in ("F", "KhongDat"):
            failed += 1
        else:
            warnings.append(label + " · Chưa xác định đạt hoặc không đạt")
    for key, eligible in enrolled.items():
        if key not in graded:
            (blocks if eligible else warnings).append(
                " · ".join(key)
                + (
                    " · Chưa tổng hợp"
                    if eligible
                    else " · Không đủ điều kiện, chưa có điểm"
                )
            )
    attempts = []
    absent = marked = 0
    for r in exams:
        k = r.lich_thi.lop_hp_id
        label = f"{k} · {r.sinh_vien_id} · {r.lich_thi_id}"
        state = r.trang_thai_diem_danh
        case = getattr(r, "ho_so_vang_thi", None)
        attempts.append(
            {
                "id": r.pk,
                "course": k,
                "student": r.sinh_vien_id,
                "exam": r.lich_thi_id,
                "status": state,
                "case": case.trang_thai if case else None,
                "score": str(r.diem_cuoi_cung)
                if r.diem_cuoi_cung is not None
                else None,
            }
        )
        if state in ("Vang", "CoMat", "CoMatMuon", "ViPham"):
            marked += 1
        else:
            blocks.append(label + " · Chưa điểm danh")
        if state == "Vang":
            absent += 1
        if (state == "Vang" and not case) or (
            case and case.trang_thai not in ("TuChoi", "DaBoTriDotKhac")
        ):
            blocks.append(label + " · Vắng thi chưa xử lý xong")
        if (k, r.sinh_vien_id) not in enrolled:
            blocks.append(label + " · Thí sinh ngoài ghi danh")
        elif not enrolled[k, r.sinh_vien_id]:
            blocks.append(label + " · Lượt thi ngoài danh sách đủ điều kiện")
    appeals = []
    appealed = set()
    for a in (
        m.DonPhucKhao.objects.filter(
            Q(lich_thi__lop_hp_id__in=keys)
            | Q(ma_phach__thi_sinh__lich_thi__lop_hp_id__in=keys)
        )
        .select_related("lich_thi", "ma_phach__thi_sinh__lich_thi")
        .order_by("pk")
    ):
        exam = a.effective_lich_thi
        course = exam.lop_hp_id if exam else None
        key = course, a.effective_sinh_vien_id
        if key in enrolled:
            appealed.add(key)
        else:
            blocks.append(f"{a.pk} · Phúc khảo ngoài ghi danh")
        appeals.append(
            {
                "id": a.pk,
                "course": course,
                "student": a.effective_sinh_vien_id,
                "status": a.trang_thai,
                "published": bool(a.ngay_cong_bo),
            }
        )
        if not a.ngay_cong_bo and a.trang_thai not in ("TuChoi", "DaHuy", "DaCongBo"):
            blocks.append(f"{course} · {a.pk} · Phúc khảo chưa hoàn tất công bố")
    return {
        "year": year,
        "term": term,
        "courses": names,
        "roster": [[k, s, e] for (k, s), e in enrolled.items()],
        "results": results,
        "attempts": attempts,
        "appeals": appeals,
        "blocks": blocks,
        "warnings": warnings,
        "stats": {
            "classes": len(keys),
            "enrolled": len(enrolled),
            "approved": approved,
            "published": published,
            "passed": passed,
            "failed": failed,
            "unclassified": approved - passed - failed,
            "absent": absent,
            "marked": marked,
            "appealed": len(appealed),
            "applications": len(appeals),
        },
    }
