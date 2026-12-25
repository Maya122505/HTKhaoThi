from django.db import transaction
from django.conf import settings
from django.http import JsonResponse
from django.utils import timezone
from rest_framework.response import Response

from ..models import AuditLog, ExamArchive, KyThi, User
from ..services.closeout import build_snapshot
from .views_common import RoleAPIView, apply_native_plan
from ..services.firestore_repository import FirestoreRepository


def metadata(archive):
    return dict(id=archive.pk, closed_at=archive.closed_at, closed_by=archive.closed_by.username,
                note=archive.note, reopened_at=archive.reopened_at, reason=archive.reason,
                reopened_by=archive.reopened_by.username if archive.reopened_by_id else None)


class ExamCloseoutAPI(RoleAPIView):
    required_roles = ('tkt', 'ldp')

    def get(self, request):
        if getattr(settings, 'FIREBASE_READS', False) and not request.query_params.get('ky_thi'):
            rows = FirestoreRepository(KyThi).list()
            return Response(sorted([
                {
                    'ma_ky_thi': row.get('_source_pk'),
                    'ten_ky_thi': row.get('ten_ky_thi'),
                    'nam_hoc': row.get('nam_hoc'),
                    'hoc_ky': row.get('hoc_ky'),
                    'dot_thi': row.get('dot_thi'),
                    'trang_thai': row.get('trang_thai'),
                } for row in rows
            ], key=lambda item: (item.get('ngay_bat_dau') or '', item['ma_ky_thi']), reverse=True))
        exams = KyThi.objects.order_by('-ngay_bat_dau', 'pk')
        key = request.query_params.get('ky_thi')
        if not key:
            return Response(list(exams.values('ma_ky_thi', 'ten_ky_thi', 'nam_hoc', 'hoc_ky', 'dot_thi', 'trang_thai')))
        exam = exams.filter(pk=key).first()
        if not exam:
            return Response({'error': 'Không tìm thấy kỳ thi.'}, status=404)
        history = list(exam.archives.select_related('closed_by', 'reopened_by').defer('snapshot'))
        active = next((entry for entry in history if not entry.reopened_at), None)
        if active:
            snapshot, version = active.snapshot, str(active.pk)
        else:
            snapshot, version = build_snapshot(exam)
        counts = {key: len(snapshot[key]) for key in ('schedules', 'roster', 'bags', 'appeals', 'receipts', 'incidents', 'papers', 'batches')}
        return Response(dict(status=exam.trang_thai, version=version, counts=counts, issues=snapshot['issues'],
                             cutoff=snapshot['cutoff'], history=[metadata(a) for a in history]),
                        headers={'Cache-Control': 'private, no-store'})

    @transaction.atomic
    def post(self, request):
        if request.user.role != 'ldp':
            return Response({'error': 'Chỉ LĐP được đóng hoặc mở lại kỳ thi.'}, status=403)
        data = request.data
        if not isinstance(data, dict) or data.get('action') not in ('close', 'reopen'):
            return Response({'error': 'Thao tác không hợp lệ.'}, status=400)
        if not isinstance(data.get('password'), str) or not request.user.check_password(data['password']):
            return Response({'error': 'Mật khẩu xác nhận không đúng.'}, status=403)
        note = data.get('note', '')
        if not isinstance(note, str) or len(note) > 2000:
            return Response({'error': 'Ghi chú tối đa 2000 ký tự.'}, status=400)
        note = note.strip()
        exam = KyThi.objects.select_for_update().filter(pk=data.get('ky_thi')).first()
        if not exam:
            return Response({'error': 'Không tìm thấy kỳ thi.'}, status=404)

        def _apply():
            current_exam = KyThi.objects.select_for_update().get(pk=exam.pk)
            active = current_exam.archives.filter(reopened_at__isnull=True).first()
            if data['action'] == 'reopen':
                if not active or current_exam.trang_thai != 'DaKetThuc' or data.get('version') != str(active.pk):
                    return Response({'error': 'Bản lưu không còn hiệu lực. Hãy kiểm tra lại.'}, status=409)
                if not note:
                    return Response({'error': 'Cần ghi rõ lý do mở lại kỳ thi.'}, status=400)
                active.reopened_by, active.reopened_at, active.reason = request.user, timezone.now(), note
                active.save(update_fields=['reopened_by', 'reopened_at', 'reason'])
                current_exam.trang_thai = active.snapshot['status']
                action = 'Mở lại'
            else:
                if active or current_exam.trang_thai != 'DaPheDuyet':
                    return Response({'error': 'Chỉ đóng kỳ đã được phê duyệt và chưa kết thúc.'}, status=409)
                snapshot, version = build_snapshot(current_exam)
                if any(not issue['warning'] for issue in snapshot['issues']):
                    return Response({'error': 'Kỳ thi còn hồ sơ chưa hoàn tất. Vui lòng kiểm tra lại.'}, status=409)
                if data.get('version') != version:
                    return Response({'error': 'Dữ liệu đã thay đổi. Hãy tải lại bảng kiểm.'}, status=409)
                if snapshot['issues'] and not note:
                    return Response({'error': 'Ghi rõ kết quả xác minh các cảnh báo trước khi đóng kỳ.'}, status=400)
                active = ExamArchive.objects.create(exam=current_exam, closed_by=request.user, note=note, snapshot=snapshot)
                current_exam.trang_thai = 'DaKetThuc'
                action = 'Kết thúc'
            current_exam.save(update_fields=['trang_thai', 'updated_at'])
            AuditLog.objects.create(actor=request.user, action=f'{action} kỳ {current_exam.pk}, bản lưu #{active.pk}. {note}')
            return Response({'status': current_exam.trang_thai, 'archive': active.pk})

        if settings.FIREBASE_NATIVE_CLOSEOUT:
            _, res = apply_native_plan(
                f'exam_{data["action"]}',
                request.user,
                tracked=[(KyThi, {'pk': exam.pk}), (ExamArchive, {'exam_id': exam.pk})],
                execute=_apply,
            )
            return res
        return _apply()


class ExamArchiveAPI(RoleAPIView):
    required_roles = ('tkt', 'ldp')

    def get(self, request, pk):
        if getattr(settings, 'FIREBASE_READS', False):
            rows = FirestoreRepository(ExamArchive).list()
            archive = next((row for row in rows if str(row.get('_source_pk')) == str(pk)), None)
            if not archive:
                return Response({'error': 'Không tìm thấy bản lưu.'}, status=404)
            users = {r.get('_source_pk'): r for r in FirestoreRepository(User).list()}
            closed_by = users.get(archive.get('closed_by_id'), {})
            reopened_by = users.get(archive.get('reopened_by_id'), {})
            data = {
                'archive': {
                    'id': archive.get('_source_pk'), 'closed_at': archive.get('closed_at'),
                    'closed_by': closed_by.get('username'), 'note': archive.get('note'),
                    'reopened_at': archive.get('reopened_at'),
                    'reason': archive.get('reason'), 'reopened_by': reopened_by.get('username') if archive.get('reopened_by_id') else None,
                },
                'snapshot': archive.get('snapshot') or {},
            }
            return JsonResponse(data, json_dumps_params={'ensure_ascii': False, 'indent': 2},
                                headers={'Content-Disposition': f'attachment; filename="exam-archive-{pk}.json"',
                                         'Cache-Control': 'private, no-store'})
        archive = ExamArchive.objects.select_related('closed_by', 'reopened_by').filter(pk=pk).first()
        if not archive:
            return Response({'error': 'Không tìm thấy bản lưu.'}, status=404)
        AuditLog.objects.create(actor=request.user, action=f'Tải bản lưu #{archive.pk} của kỳ {archive.exam_id}')
        return JsonResponse({'archive': metadata(archive), 'snapshot': archive.snapshot},
                            json_dumps_params={'ensure_ascii': False, 'indent': 2},
                            headers={'Content-Disposition': f'attachment; filename="exam-archive-{archive.pk}.json"',
                                     'Cache-Control': 'private, no-store'})
