from django.db import transaction
from django.conf import settings
from rest_framework.parsers import JSONParser
from rest_framework.response import Response

from ..models import EligibilityReview, EligibilityPolicy, HocPhan, LopHocPhan, User
from ..services.firestore_repository import FirestoreRepository, model_from_record
from ..services.scheduling import semester_code
from ..services.eligibility import (
    EligibilityError,
    configure,
    decide,
    evaluate,
    policy_for,
    policy_form,
    scope,
    submit,
)
from .views_common import RoleAPIView, apply_native_plan


def summarize(review):
    return {
        "id": review.pk,
        "status": review.status,
        "policy": review.policy_id,
        "by": review.submitted_by.username,
        "time": review.submitted_at,
        "note": review.note,
        "reviewer": review.reviewed_by.username if review.reviewed_by else "",
        "reviewed_at": review.reviewed_at,
        "count": sum(r["result"] for r in review.roster),
        "total": len(review.roster),
    }


class EligibilityAPI(RoleAPIView):
    required_roles = ("cvht", "tkt", "ldp")
    parser_classes = (JSONParser,)

    def get(self, request):
        role = request.user.role
        key = request.query_params.get("lop_hp")
        courses = LopHocPhan.objects.select_related("hoc_phan").order_by(
            "-nam_hoc", "hoc_ky", "pk"
        )
        headers = {"Cache-Control": "private, no-store"}
        if settings.FIREBASE_READS and not key:
            subjects = {row['_source_pk']: row for row in FirestoreRepository(HocPhan).list()}
            pending = {row['course_id'] for row in FirestoreRepository(EligibilityReview).list(filters={'status': 'PENDING'})}
            classes = FirestoreRepository(LopHocPhan).list()
            classes.sort(key=lambda row: (row['hoc_ky'], row['_source_pk']))
            classes.sort(key=lambda row: row['nam_hoc'], reverse=True)
            return Response([{'id': row['_source_pk'], 'name': subjects[row['hoc_phan_id']]['ten_hoc_phan'],
                              'subject': row['hoc_phan_id'], 'term': semester_code(row['hoc_ky']),
                              'year': row['nam_hoc'], 'pending': row['_source_pk'] in pending} for row in classes], headers=headers)
        if settings.FIREBASE_READS and role != 'cvht' and key and request.query_params.get('review'):
            version = request.query_params['review']
            if not version.isascii() or not version.isdigit() or len(version) > 18:
                return Response({'error': 'Sai phiên bản.'}, status=400)
            if not FirestoreRepository(LopHocPhan).get(key):
                return Response({'error': 'Không tìm thấy lớp học phần.'}, status=404)
            row = FirestoreRepository(EligibilityReview).get(int(version))
            if not row or row['course_id'] != key:
                return Response({'error': 'Không tìm thấy phiên bản của lớp.'}, status=404)
            policy = FirestoreRepository(EligibilityPolicy).get(row['policy_id'])
            users = FirestoreRepository(User)
            submitter = users.get(row['submitted_by_id'])
            reviewer = users.get(row['reviewed_by_id']) if row['reviewed_by_id'] else None
            return Response({'id': row['_source_pk'], 'status': row['status'], 'policy': row['policy_id'],
                             'by': submitter['username'], 'time': row['submitted_at'], 'note': row['note'],
                             'reviewer': reviewer['username'] if reviewer else '', 'reviewed_at': row['reviewed_at'],
                             'count': sum(item['result'] for item in row['roster']), 'total': len(row['roster']),
                             'rows': row['roster'], 'basis': policy['basis']}, headers=headers)
        if settings.FIREBASE_READS and key:
            from ..services.component_grades import GradeBook
            from ..services.eligibility import firestore_policy_and_history
            from ..models import LichThi
            row = FirestoreRepository(LopHocPhan).get(key)
            if not row:
                return Response({'error': 'Không tìm thấy lớp học phần.'}, status=404)
            course = model_from_record(LopHocPhan, row)
            book = GradeBook.from_firestore(course, request.user)
            policy, history = firestore_policy_and_history(course)
            data = policy_form(course, policy, book=book)
            matches = FirestoreRepository(LopHocPhan).list(filters={'hoc_phan_id': course.hoc_phan_id, 'nam_hoc': course.nam_hoc})
            matches.sort(key=lambda item: (item['hoc_ky'], item['_source_pk']))
            data['scope'] = [item['_source_pk'] for item in matches if semester_code(item['hoc_ky']) == scope(course)[2]]
            if role == 'cvht':
                return Response(data, headers=headers)
            latest = history[0] if history else None
            report = evaluate(course, policy, latest, book=book)
            user_ids = [key for item in history for key in (item.submitted_by_id, item.reviewed_by_id)]
            users = FirestoreRepository(User).get_many(user_ids)
            for item in history:
                item.submitted_by = model_from_record(User, users[item.submitted_by_id])
                if item.reviewed_by_id:
                    item.reviewed_by = model_from_record(User, users[item.reviewed_by_id])
            data.update(report)
            data['history'] = [summarize(item) for item in history]
            data['schedules'] = [item['_source_pk'] for item in FirestoreRepository(LichThi).list(filters={'lop_hp_id': key})]
            if latest and report['state'] in ('PENDING', 'APPROVED', 'REJECTED'):
                data['rows'] = latest.roster
            return Response(data, headers=headers)
        if not key:
            pending = set(
                EligibilityReview.objects.filter(status="PENDING").values_list(
                    "course_id", flat=True
                )
            )
            return Response(
                [
                    {
                        "id": c.pk,
                        "name": c.hoc_phan.ten_hoc_phan,
                        "subject": c.hoc_phan_id,
                        "term": scope(c)[2],
                        "year": c.nam_hoc,
                        "pending": c.pk in pending,
                    }
                    for c in courses
                ],
                headers=headers,
            )
        c = courses.filter(pk=key).first()
        if not c:
            return Response({"error": "Không tìm thấy lớp học phần."}, status=404)
        p = policy_for(c)
        data = policy_form(c, p)
        data["scope"] = [
            k.pk
            for k in courses.filter(hoc_phan_id=c.hoc_phan_id, nam_hoc=c.nam_hoc)
            if scope(k) == scope(c)
        ]
        if role == "cvht":
            return Response(data, headers=headers)
        history = EligibilityReview.objects.filter(course=c).select_related(
            "submitted_by", "reviewed_by", "policy"
        )
        if request.query_params.get("review"):
            version = request.query_params["review"]
            if not version.isascii() or not version.isdigit() or len(version) > 18:
                return Response({"error": "Sai phiên bản."}, status=400)
            record = history.filter(pk=version).first()
            if not record:
                return Response(
                    {"error": "Không tìm thấy phiên bản của lớp."}, status=404
                )
            return Response(
                {
                    **summarize(record),
                    "rows": record.roster,
                    "basis": record.policy.basis,
                },
                headers=headers,
            )
        latest = history.first()
        report = evaluate(c, p, latest)
        data.update(report)
        data["history"] = [summarize(r) for r in history]
        data["schedules"] = list(c.lich_thi.values_list("pk", flat=True))
        if latest and report["state"] in ("PENDING", "APPROVED", "REJECTED"):
            data["rows"] = latest.roster
        return Response(data, headers=headers)

    @transaction.atomic
    def post(self, request):
        data = request.data
        if not isinstance(data, dict) or not isinstance(data.get("lop_hp"), str):
            return Response({"error": "Thiếu lớp học phần."}, status=400)
        allowed = {
            "cvht": ("configure",),
            "tkt": ("submit",),
            "ldp": ("approve", "reject"),
        }
        action = data.get("action")
        if action not in allowed.get(request.user.role, ()):
            return Response({"error": "Không có quyền xử lý bước này."}, status=403)
        course = (
            LopHocPhan.objects.select_for_update().filter(pk=data["lop_hp"]).first()
        )
        if not course:
            return Response({"error": "Không tìm thấy lớp học phần."}, status=404)
        HocPhan.objects.select_for_update().get(pk=course.hoc_phan_id)
        try:
            if action == "configure":
                def _apply_cfg():
                    return {"id": configure(course, request.user, data).pk}

                if settings.FIREBASE_NATIVE_ELIGIBILITY:
                    subject_id, year, term = scope(course)
                    _, payload = apply_native_plan(
                        "eligibility_configure",
                        request.user,
                        tracked=[
                            (
                                EligibilityPolicy,
                                {"subject_id": subject_id, "year": year, "semester": term},
                            )
                        ],
                        execute=_apply_cfg,
                    )
                    return Response(payload, status=201)
                return Response(_apply_cfg(), status=201)

            def _apply_review():
                p = policy_for(course)
                latest = (
                    EligibilityReview.objects.select_for_update()
                    .filter(course=course)
                    .first()
                )
                if action == "submit":
                    return ({"id": submit(course, request.user, data, p, latest).pk}, 201)
                return (summarize(decide(course, request.user, data, p, latest)), 200)

            if settings.FIREBASE_NATIVE_ELIGIBILITY:
                p = policy_for(course)
                extra = [(EligibilityPolicy, {"pk": p.pk})] if p else []
                _, (payload, code) = apply_native_plan(
                    f"eligibility_{action}",
                    request.user,
                    tracked=[(EligibilityReview, {"course_id": course.pk})],
                    extra_checks=extra,
                    execute=_apply_review,
                )
                return Response(payload, status=code)
            payload, code = _apply_review()
            return Response(payload, status=code)
        except EligibilityError as exc:
            transaction.set_rollback(True)
            return Response({"error": str(exc)}, status=exc.status)
