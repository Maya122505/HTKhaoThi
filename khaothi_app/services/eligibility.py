"""Eligibility decisions are scoped to one course offering, independent of MIS ownership."""

import hashlib
import json
from collections import defaultdict, namedtuple
from types import SimpleNamespace
from decimal import Decimal, InvalidOperation

from django.utils import timezone

from ..models import (
    AuditLog,
    CauHinhDiemHocPhan,
    ComponentSheet,
    ComponentUnlock,
    DiemThanhPhan,
    EligibilityPolicy,
    EligibilityReview,
    LopHocPhan,
    LopHocPhanSinhVien,
)
from .regulation_codes import normalize_regulation_code as rule
from .scheduling import semester_code


class EligibilityError(Exception):
    def __init__(self, message, status=409):
        super().__init__(message)
        self.status = status


def reason(value):
    if not isinstance(value, str) or not 1 <= len(value.strip()) <= 500:
        raise EligibilityError("Cần nhập căn cứ hoặc lý do từ 1 đến 500 ký tự.", 400)
    return value.strip()


def scope(course):
    return course.hoc_phan_id, course.nam_hoc, semester_code(course.hoc_ky)


def policy_for(course):
    subject, year, term = scope(course)
    return EligibilityPolicy.objects.filter(
        subject_id=subject, year=year, semester=term
    ).first()


def digest(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, default=str, ensure_ascii=False).encode()
    ).hexdigest()


def columns(course):
    return {
        str(c.pk): c
        for c in CauHinhDiemHocPhan.objects.filter(
            hoc_phan_id=course.hoc_phan_id, loai_diem="ThanhPhan"
        ).order_by("pk")
    }


def policy_form(course, policy, *, book=None):
    settings = {c["id"]: c["min"] for c in policy.criteria} if policy else {}
    items = [
        {
            "id": k,
            "name": v.ten_cot_diem,
            "rule": v.ma_quy_che_dao_tao,
            "max": str(v.thang_diem_toi_da),
            "min": settings.get(k, ""),
        }
        for k, v in (book.columns if book is not None else columns(course)).items()
    ]
    key = policy.pk if policy else None
    return {
        "policy": key,
        "basis": policy.basis if policy else "",
        "columns": items,
        "version": digest([scope(course), key, items]),
    }


def configure(course, actor, body):
    subject, year, term = scope(course)
    if not subject or not year or not term:
        raise EligibilityError("Lớp thiếu học phần, năm học hoặc học kỳ.")
    policy = policy_for(course)
    if body.get("version") != policy_form(course, policy)["version"]:
        raise EligibilityError("Cấu hình đã thay đổi. Hãy tải lại.")
    basis = reason(body.get("basis"))
    incoming = body.get("criteria")
    if not isinstance(incoming, list):
        raise EligibilityError("Thiếu danh sách tiêu chí.", 400)
    available = columns(course)
    seen = set()
    criteria = []
    for item in incoming:
        key = str(item.get("id")) if isinstance(item, dict) else ""
        cfg = available.get(key)
        if not cfg or key in seen or not rule(cfg.ma_quy_che_dao_tao):
            raise EligibilityError(
                "Cột điểm bị lặp, sai học phần hoặc chưa gắn quy chế.", 400
            )
        seen.add(key)
        try:
            threshold = Decimal(str(item.get("min")).strip().replace(",", "."))
        except (ValueError, InvalidOperation) as exc:
            raise EligibilityError("Ngưỡng điểm không hợp lệ.", 400) from exc
        if (
            not threshold.is_finite()
            or threshold < 0
            or threshold > cfg.thang_diem_toi_da
            or -threshold.as_tuple().exponent > cfg.so_chu_so_thap_phan
        ):
            raise EligibilityError(
                f"Kiểm tra ngưỡng, thang điểm và số lẻ của {cfg.ten_cot_diem}.", 400
            )
        criteria.append(
            {
                "id": key,
                "name": cfg.ten_cot_diem,
                "max": str(cfg.thang_diem_toi_da),
                "rule": rule(cfg.ma_quy_che_dao_tao),
                "min": str(threshold),
            }
        )
    if not criteria and body.get("registration_only") is not True:
        raise EligibilityError(
            "Chọn tiêu chí hoặc xác nhận chỉ xét theo đăng ký lớp.", 400
        )
    policy = EligibilityPolicy.objects.create(
        subject_id=subject,
        year=year,
        semester=term,
        criteria=criteria,
        basis=basis,
        created_by=actor,
    )
    AuditLog.objects.create(
        actor=actor,
        action=f"Cấu hình xét dự thi #{policy.pk} · {subject} · {year} · {term}",
    )
    return policy


def evaluate(course, policy, latest=None, *, book=None):
    requirements = policy.criteria if policy else []
    roster = book.enrollments if book is not None else list(
        LopHocPhanSinhVien.objects.filter(lop_hp=course)
        .select_related("sinh_vien")
        .order_by("sinh_vien_id")
    )
    blocks = []
    grades = {}
    sheet_version = None
    if not roster:
        blocks.append("Chưa có sinh viên ghi danh.")
    if requirements:
        available = book.columns if book is not None else columns(course)
        for item in requirements:
            cfg = available.get(item["id"])
            if (
                not cfg
                or rule(cfg.ma_quy_che_dao_tao) != item["rule"]
                or str(cfg.thang_diem_toi_da) != item["max"]
                or cfg.ten_cot_diem != item["name"]
            ):
                blocks.append("Cột điểm đã thay đổi. CVHT cần cập nhật tiêu chí.")
                break
        sheet = (book.sheet if book.sheet.pk else None) if book is not None else ComponentSheet.objects.filter(course=course).first()
        if (
            not sheet
            or not sheet.sealed_at
            or (book.pending if book is not None else sheet.requests.filter(status="PENDING").exists())
        ):
            blocks.append("Điểm thành phần chưa chốt hoặc đang có yêu cầu mở khóa.")
        sheet_version = sheet.revision if sheet else None
        grades = {(row.sinh_vien_id, str(row.cau_hinh_id)): row.diem for row in book.marks} if book is not None else {
            (sid, str(cid)): score
            for sid, cid, score in DiemThanhPhan.objects.filter(
                lop_hp=course, cau_hinh_id__in=[x["id"] for x in requirements]
            ).values_list("sinh_vien_id", "cau_hinh_id", "diem")
        }
    rows = []
    for reg in roster:
        sv = reg.sinh_vien
        code = rule(sv.ma_quy_che_dao_tao)
        applicable = [r for r in requirements if r["rule"] == code]
        checks = [
            "Đăng ký lớp cho phép dự thi"
            if reg.is_eligible
            else "Đăng ký lớp không cho phép dự thi"
        ]
        passed = reg.is_eligible
        missing = False
        if requirements and not applicable:
            missing = True
            checks.append("Chưa có tiêu chí khớp quy chế của sinh viên")
        for r in applicable:
            score = grades.get((sv.pk, r["id"]))
            if score is None:
                missing = True
                checks.append(f"{r['name']} chưa có điểm")
            else:
                ok = score >= Decimal(r["min"])
                passed = passed and ok
                checks.append(
                    f"{r['name']} {score.normalize():f} {'≥' if ok else '<'} {r['min']}"
                )
        automatic = None if missing or blocks else passed
        rows.append(
            {
                "id": sv.pk,
                "name": sv.ho_ten,
                "rule": code,
                "source": reg.is_eligible,
                "auto": automatic,
                "result": automatic,
                "checks": checks,
                "reason": "",
            }
        )
    fingerprint = digest(
        [
            course.pk,
            scope(course),
            policy.pk if policy else None,
            sheet_version,
            blocks,
            rows,
        ]
    )
    state = "LEGACY" if not policy else "DRAFT"
    if latest:
        state = latest.status if latest.fingerprint == fingerprint else "STALE"
    return {
        "state": state,
        "rows": rows,
        "blocks": blocks,
        "fingerprint": fingerprint,
        "version": digest([fingerprint, latest.pk if latest else None, state]),
    }


def submit(course, actor, body, policy, latest):
    if not policy:
        raise EligibilityError("CVHT chưa cấu hình xét duyệt cho học phần này.")
    report = evaluate(course, policy, latest)
    if body.get("version") != report["version"] or report["state"] == "PENDING":
        raise EligibilityError(
            "Danh sách đã thay đổi hoặc đang chờ duyệt. Hãy tải lại."
        )
    if report["blocks"]:
        raise EligibilityError(report["blocks"][0])
    overrides = body.get("overrides", [])
    if not isinstance(overrides, list):
        raise EligibilityError("Danh sách điều chỉnh không hợp lệ.", 400)
    rows = {r["id"]: r for r in report["rows"]}
    seen = set()
    for item in overrides:
        code = item.get("id") if isinstance(item, dict) else None
        if (
            not isinstance(code, str)
            or code not in rows
            or code in seen
            or type(item.get("result")) is not bool
        ):
            raise EligibilityError(
                "Điều chỉnh sai sinh viên, trùng mã hoặc sai kết luận.", 400
            )
        seen.add(code)
        rows[code].update(result=item["result"], reason=reason(item.get("reason")))
    if any(row["result"] is None for row in rows.values()):
        raise EligibilityError(
            "Còn sinh viên cần đối chiếu. Hãy giải quyết trước khi trình."
        )
    if latest and report["state"] == "APPROVED" and latest.roster == report["rows"]:
        raise EligibilityError("Danh sách này đã được chốt và không có thay đổi.")
    if latest and latest.status == "PENDING":
        latest.status = "SUPERSEDED"
        latest.save(update_fields=["status"])
    review = EligibilityReview.objects.create(
        course=course,
        policy=policy,
        roster=report["rows"],
        fingerprint=report["fingerprint"],
        submitted_by=actor,
    )
    AuditLog.objects.create(
        actor=actor,
        action=f"Trình danh sách dự thi {course.pk} #{review.pk} · {len(seen)} điều chỉnh",
    )
    return review


def decide(course, actor, body, policy, latest):
    if (
        not latest
        or latest.status != "PENDING"
        or type(body.get("id")) is not int
        or body["id"] != latest.pk
    ):
        raise EligibilityError("Danh sách không còn chờ duyệt.")
    if latest.submitted_by_id == actor.pk:
        raise EligibilityError("Không được tự duyệt danh sách.", 403)
    if not isinstance(body.get("password"), str) or not actor.check_password(
        body["password"]
    ):
        raise EligibilityError("Mật khẩu xác nhận không đúng.", 401)
    if body["action"] == "approve":
        report = evaluate(course, policy, latest)
        if (
            report["state"] != "PENDING"
            or report["blocks"]
            or report["version"] != body.get("version")
        ):
            raise EligibilityError(
                "Nguồn xét đã thay đổi. TKT cần xét lại và trình phiên bản mới."
            )
        latest.status = "APPROVED"
    else:
        latest.status = "REJECTED"
    latest.note = reason(body.get("note"))
    latest.reviewed_at = timezone.now()
    latest.reviewed_by = actor
    latest.save()
    AuditLog.objects.create(
        actor=actor, action=f"Xét dự thi {course.pk} #{latest.pk} · {latest.status}"
    )
    return latest


def resolution(course, policy, latest, *, book=None):
    if not policy and not latest:
        return None, None, ""
    if not latest or latest.status != "APPROVED":
        return set(), None, "Danh sách dự thi chưa được LĐP phê duyệt và chốt."
    report = evaluate(course, policy, latest, book=book)
    if report["state"] != "APPROVED" or report["blocks"]:
        return set(), None, "Nguồn xét dự thi thay đổi. TKT cần xét lại."
    return {r["id"] for r in latest.roster if r["result"]}, latest, ""


def resolve(course):
    return resolution(
        course,
        policy_for(course),
        EligibilityReview.objects.filter(course=course).first(),
    )


def firestore_policy_and_history(course):
    from .firestore_repository import FirestoreRepository, model_from_record
    subject, year, term = scope(course)
    policies = FirestoreRepository(EligibilityPolicy).list(filters={'subject_id': subject, 'year': year, 'semester': term})
    policy = model_from_record(EligibilityPolicy, max(policies, key=lambda row: row['_source_pk'])) if policies else None
    rows = FirestoreRepository(EligibilityReview).list(filters={'course_id': course.pk})
    history = [model_from_record(EligibilityReview, row) for row in sorted(rows, key=lambda row: row['_source_pk'], reverse=True)]
    return policy, history


def resolve_firestore(course, book):
    policy, history = firestore_policy_and_history(course)
    return resolution(course, policy, history[0] if history else None, book=book)


def decisions_firestore(class_rows):
    from .component_grades import GradeBook
    from .firestore_repository import FirestoreRepository, model_from_record
    policies, latest = {}, {}
    for row in sorted(FirestoreRepository(EligibilityPolicy).list(), key=lambda item: item['_source_pk'], reverse=True):
        policies.setdefault((row['subject_id'], row['year'], row['semester']), model_from_record(EligibilityPolicy, row))
    for row in sorted(FirestoreRepository(EligibilityReview).list(), key=lambda item: item['_source_pk'], reverse=True):
        latest.setdefault(row['course_id'], model_from_record(EligibilityReview, row))
    result = {}
    for row in class_rows:
        course = model_from_record(LopHocPhan, row)
        policy, review = policies.get(scope(course)), latest.get(course.pk)
        if not policy and not review:
            continue
        book = GradeBook.from_firestore(course, None) if review and review.status == 'APPROVED' else None
        ids, _, block = resolution(course, policy, review, book=book)
        result[course.pk] = (ids, block)
    return result


def _review_books(courses):
    """Batch the same inputs used by evaluate(), preserving roster fingerprint order."""
    if not courses:
        return {}
    columns_by_subject = defaultdict(dict)
    for column in CauHinhDiemHocPhan.objects.filter(
        hoc_phan_id__in={c.hoc_phan_id for c in courses}, loai_diem="ThanhPhan"
    ).order_by("pk"):
        columns_by_subject[column.hoc_phan_id][str(column.pk)] = column
    ids = [c.pk for c in courses]
    sheets = {s.course_id: s for s in ComponentSheet.objects.filter(course_id__in=ids)}
    pending = set(ComponentUnlock.objects.filter(
        sheet__course_id__in=ids, status="PENDING"
    ).values_list("sheet__course_id", flat=True))
    books = {
        c.pk: SimpleNamespace(
            columns=columns_by_subject[c.hoc_phan_id], enrollments=[], marks=[],
            sheet=sheets.get(c.pk) or ComponentSheet(course=c), pending=c.pk in pending,
        ) for c in courses
    }
    # Keep the same evaluate() contract without constructing two ORM objects per enrollment.
    Student = namedtuple("Student", "pk ho_ten ma_quy_che_dao_tao")
    Enrollment = namedtuple("Enrollment", "sinh_vien is_eligible")
    roster = LopHocPhanSinhVien.objects.filter(lop_hp_id__in=ids).order_by(
        "lop_hp_id", "sinh_vien_id"
    ).values_list("lop_hp_id", "is_eligible", "sinh_vien_id",
                  "sinh_vien__ho_ten", "sinh_vien__ma_quy_che_dao_tao")
    for course_id, eligible, sid, name, regulation in roster.iterator():
        books[course_id].enrollments.append(Enrollment(Student(sid, name, regulation), eligible))
    for mark in DiemThanhPhan.objects.filter(lop_hp_id__in=ids).values_list(
        "lop_hp_id", "sinh_vien_id", "cau_hinh_id", "diem", named=True
    ).iterator():
        books[mark.lop_hp_id].marks.append(mark)
    return books


def decisions(course_ids):
    policies = {}
    for p in EligibilityPolicy.objects.all():
        policies.setdefault((p.subject_id, p.year, p.semester), p)
    latest = {}
    for r in EligibilityReview.objects.filter(course_id__in=course_ids):
        latest.setdefault(r.course_id, r)
    if not policies and not latest:
        return {}
    courses = list(LopHocPhan.objects.filter(pk__in=course_ids))
    books = _review_books([c for c in courses if c.pk in latest and latest[c.pk].status == "APPROVED"])
    result = {}
    for c in courses:
        if scope(c) in policies or c.pk in latest:
            ids, _, block = resolution(c, policies.get(scope(c)), latest.get(c.pk), book=books.get(c.pk))
            result[c.pk] = (ids, block)
    return result
