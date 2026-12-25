from django.db import IntegrityError, transaction
from django.conf import settings
from django.utils import timezone
from rest_framework.response import Response

from ..models import AuditLog, SemesterArchive
from ..services.scheduling import semester_code
from ..services.semester import digest, report
from .views_common import RoleAPIView, apply_native_plan
from ..services.firestore_repository import FirestoreRepository
from ..models import User


def error(message, status=409):
    return Response({"error": message}, status=status)


def response(data):
    return Response(data, headers={"Cache-Control": "private, no-store"})


def history(rows):
    return [
        {
            "id": r.pk,
            "closed": r.closed_at,
            "actor": r.closed_by.username,
            "note": r.note,
            "reopened": r.reopened_at,
            "by": r.reopened_by.username if r.reopened_by_id else "",
            "reason": r.reason,
            "digest": r.digest,
        }
        for r in rows.select_related("closed_by", "reopened_by").defer("snapshot")
    ]


class SemesterAPI(RoleAPIView):
    required_roles = ("ldp",)

    def get(self, request):
        if getattr(settings, 'FIREBASE_READS', False):
            users = {r.get('_source_pk'): r for r in FirestoreRepository(User).list()}

            def fs_history(rows):
                result = []
                for row in rows:
                    closed_by = users.get(row.get('closed_by_id'), {})
                    reopened_by = users.get(row.get('reopened_by_id'), {})
                    result.append({
                        'id': row.get('_source_pk'),
                        'closed': row.get('closed_at'),
                        'actor': closed_by.get('username'),
                        'note': row.get('note'),
                        'reopened': row.get('reopened_at'),
                        'by': reopened_by.get('username', '') if row.get('reopened_by_id') else '',
                        'reason': row.get('reason'),
                        'digest': row.get('digest'),
                    })
                return result

            if 'archive' in request.query_params:
                key = request.query_params['archive']
                if not key.isascii() or not key.isdigit() or len(key) > 18:
                    return error('Mã lưu trữ không hợp lệ.', 400)
                rows = FirestoreRepository(SemesterArchive).list()
                item = next((row for row in rows if str(row.get('_source_pk')) == key), None)
                if not item:
                    return error('Không tìm thấy bản lưu.', 404)
                snapshot = item.get('snapshot') or {}
                if digest(snapshot) != item.get('digest'):
                    return error('Bản lưu không khớp mã kiểm tra.')
                return response({'archive': fs_history([item])[0], 'snapshot': snapshot})

            year = request.query_params.get('year', '')
            term = semester_code(request.query_params.get('term'))
            if not year or not term:
                return error('Chọn năm học và học kỳ.', 400)
            rows = sorted(FirestoreRepository(SemesterArchive).list(filters={'year': year, 'term': term}), key=lambda row: row['_source_pk'], reverse=True)
            current = next((row for row in rows if not row.get('reopened_at')), None)
            data = current.get('snapshot') if current else report(year, term)
            if data is None:
                return error('Không tìm thấy học kỳ.', 404)
            if current and digest(data) != current.get('digest'):
                return error('Bản lưu không khớp mã kiểm tra.')
            log = fs_history(rows)
            return response({
                'stats': data.get('stats', {}),
                'blocks': data.get('blocks', []),
                'warnings': data.get('warnings', []),
                'history': log,
                'closed': current.get('_source_pk') if current else None,
                'version': digest([data, log[0]['id'] if log else None, bool(current)]),
            })
        if "archive" in request.query_params:
            key = request.query_params["archive"]
            if not key.isascii() or not key.isdigit() or len(key) > 18:
                return error("Mã lưu trữ không hợp lệ.", 400)
            item = SemesterArchive.objects.filter(pk=key).first()
            if not item:
                return error("Không tìm thấy bản lưu.", 404)
            if digest(item.snapshot) != item.digest:
                return error("Bản lưu không khớp mã kiểm tra.")
            return response(
                {
                    "archive": history(SemesterArchive.objects.filter(pk=key))[0],
                    "snapshot": item.snapshot,
                }
            )
        year = request.query_params.get("year", "")
        term = semester_code(request.query_params.get("term"))
        if not year or not term:
            return error("Chọn năm học và học kỳ.", 400)
        rows = SemesterArchive.objects.filter(year=year, term=term)
        current = rows.filter(reopened_at=None).first()
        data = current.snapshot if current else report(year, term)
        if data is None:
            return error("Không tìm thấy học kỳ.", 404)
        if current and digest(data) != current.digest:
            return error("Bản lưu không khớp mã kiểm tra.")
        log = history(rows)
        return response(
            {
                "stats": data["stats"],
                "blocks": data["blocks"],
                "warnings": data["warnings"],
                "history": log,
                "closed": current.pk if current else None,
                "version": digest([data, log[0]["id"] if log else None, bool(current)]),
            }
        )

    def post(self, request):
        params = request.data
        if not isinstance(params, dict) or any(
            not isinstance(params.get(k), str) or not params[k].strip()
            for k in ("year", "term", "action", "version", "note", "password")
        ):
            return error(
                "Cần chọn học kỳ, thao tác, phiên bản, nhập lý do và mật khẩu.", 400
            )
        year, term = params["year"], semester_code(params["term"])
        note = params["note"].strip()
        if len(note) > 500 or params["action"] not in ("close", "reopen"):
            return error("Thao tác sai hoặc lý do quá 500 ký tự.", 400)
        if not request.user.check_password(params["password"]):
            return error("Mật khẩu xác nhận không đúng.", 403)
        def _apply():
            rows = SemesterArchive.objects.select_for_update().filter(
                year=year, term=term
            )
            last = rows.first()
            current = last if last and not last.reopened_at else None
            data = current.snapshot if current else report(year, term, locking=True)
            if data is None:
                return error("Không tìm thấy học kỳ.", 404)
            if (
                digest([data, last.pk if last else None, bool(current)])
                != params["version"]
            ):
                return error("Dữ liệu học kỳ đã thay đổi. Tải lại để đối chiếu.")
            if params["action"] == "close":
                if current or data["blocks"]:
                    return error("Học kỳ đã đóng hoặc còn hồ sơ cần xử lý.")
                item = SemesterArchive.objects.create(
                    year=year,
                    term=term,
                    snapshot=data,
                    digest=digest(data),
                    closed_by=request.user,
                    note=note,
                )
            else:
                if not current or digest(data) != current.digest:
                    return error("Học kỳ chưa đóng hoặc bản lưu bị thay đổi.")
                item = current
                item.reopened_at = timezone.now()
                item.reopened_by = request.user
                item.reason = note
                item.save(update_fields=["reopened_at", "reopened_by", "reason"])
            AuditLog.objects.create(
                actor=request.user,
                action=f"{params['action']} · {year} HK {term} · bản lưu #{item.pk}",
            )
            return response({"id": item.pk})

        try:
            with transaction.atomic():
                if settings.FIREBASE_NATIVE_CLOSEOUT:
                    _, res = apply_native_plan(
                        f'semester_{params["action"]}',
                        request.user,
                        tracked=[(SemesterArchive, {'year': year, 'term': term})],
                        execute=_apply,
                    )
                    return res
                return _apply()
        except IntegrityError:
            return error("Không thể lưu trạng thái học kỳ. Hãy tải lại để kiểm tra.")
