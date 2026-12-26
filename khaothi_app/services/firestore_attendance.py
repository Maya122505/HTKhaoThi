"""Atomic Firestore attendance and exam-session close, with durable local replay."""
from uuid import uuid4

from django.db import connection, transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from google.cloud.firestore_v1 import transactional
from google.cloud.firestore_v1.base_query import FieldFilter

from ..models import AuditLog, DanhSachThiSinh, LichThi, SuCoCoiThi, TuiBaiThi
from ..management.commands.firestore_migrate import collection_name, document_id
from .firebase_client import get_firestore_client

EVENT_COLLECTION = 'khaothi_native_attendance_events'
ATTENDANCE_STATUSES = ('CoMat', 'Vang', 'ViPham', 'CoMatMuon')


def native_events_enabled():
    from django.conf import settings
    return any(
        getattr(settings, flag, False)
        for flag in (
            'FIREBASE_NATIVE_ATTENDANCE',
            'FIREBASE_NATIVE_HANDOVER',
            'FIREBASE_NATIVE_ANONYMIZE',
            'FIREBASE_NATIVE_SCORES',
            'FIREBASE_NATIVE_APPEALS',
            'FIREBASE_NATIVE_CLOSEOUT',
            'FIREBASE_NATIVE_COMPONENT_GRADES',
            'FIREBASE_NATIVE_ELIGIBILITY',
            'FIREBASE_NATIVE_RESULTS',
            'FIREBASE_NATIVE_PAPERS',
            'FIREBASE_NATIVE_ABSENCE',
            'FIREBASE_NATIVE_PLANNING',
            'FIREBASE_NATIVE_CONFIG',
            'FIREBASE_NATIVE_CATALOG',
        )
    )


class AttendanceConflict(ValueError):
    pass


def _same_roster(snapshot, expected):
    if not snapshot.exists:
        return False
    row = snapshot.to_dict()
    return (row['lich_thi_id'], row['sinh_vien_id'], row['sbd'], row['trang_thai_diem_danh']) == (
        expected['schedule_id'], expected['student_id'], expected['sbd'], expected['before'])


def _write(tx, client, event_ref, event):
    schedule_ref = client.collection(collection_name(LichThi)).document(document_id(event['schedule_id']))
    schedule = schedule_ref.get(transaction=tx)
    if not schedule.exists or schedule.to_dict()['trang_thai_bai_thi'] != event['schedule_before']:
        raise AttendanceConflict('Trạng thái lịch thi đã thay đổi hoặc chưa đồng bộ.')
    if parse_datetime(schedule.to_dict()['created_at']) != parse_datetime(event['schedule_created']):
        raise AttendanceConflict('Lịch thi không khớp hồ sơ gốc.')
    roster = client.collection(collection_name(DanhSachThiSinh))
    references = []
    close_rows = None
    if event['kind'] == 'close':
        if not event['roster'] or any(row['before'] not in ATTENDANCE_STATUSES for row in event['roster']):
            raise AttendanceConflict('Cần xác nhận điểm danh từng thí sinh trước khi chốt ca.')
        if event['papers'] != sum(row['before'] != 'Vang' for row in event['roster']):
            raise AttendanceConflict('Số lượng bài thi không khớp điểm danh.')
        close_rows = {int(doc.to_dict()['_source_pk']): doc for doc in roster.where(filter=FieldFilter('lich_thi_id', '==', event['schedule_id'])).stream(transaction=tx)}
        if set(close_rows) != {row['id'] for row in event['roster']}:
            raise AttendanceConflict('Danh sách thí sinh của ca thi đã thay đổi.')
    for change in event['roster']:
        ref = roster.document(document_id(change['id']))
        snapshot = close_rows[change['id']] if close_rows is not None else ref.get(transaction=tx)
        if not _same_roster(snapshot, change):
            raise AttendanceConflict('Danh sách điểm danh đã thay đổi hoặc chưa đồng bộ.')
        references.append((ref, change))
    bag_ref = None
    if event['kind'] == 'receive':
        if not roster.where(filter=FieldFilter('lich_thi_id', '==', event['schedule_id'])).limit(1).get(transaction=tx):
            raise AttendanceConflict('Chưa có danh sách thí sinh đồng bộ.')
        bag_ref = client.collection(collection_name(TuiBaiThi)).document(document_id(event['bag_id']))
        bag = bag_ref.get(transaction=tx)
        if not bag.exists or bag.to_dict()['lich_thi_id'] != event['schedule_id'] or bag.to_dict()['trang_thai'] != 'DaThuHoi' or bag.to_dict()['so_luong_bai'] != event['papers'] or event['papers'] <= 0:
            raise AttendanceConflict('Túi bài thu hồi chưa đồng bộ hoặc không còn hợp lệ.')
    elif event['kind'] == 'close':
        incidents = client.collection(collection_name(SuCoCoiThi)).where(filter=FieldFilter('lich_thi_id', '==', event['schedule_id'])).stream(transaction=tx)
        reported = {doc.to_dict()['sinh_vien_id'] for doc in incidents if doc.to_dict()['loai'] == 'vi_pham'}
        if not {row['student_id'] for row in event['roster'] if row['before'] == 'ViPham'}.issubset(reported):
            raise AttendanceConflict('Thiếu biên bản vi phạm trên Firestore.')
        bag_ref = client.collection(collection_name(TuiBaiThi)).document(document_id(event['bag_id']))
        bag = bag_ref.get(transaction=tx)
        if not bag.exists or bag.to_dict()['lich_thi_id'] != event['schedule_id'] or bag.to_dict()['trang_thai'] != 'ChoThuHoi':
            raise AttendanceConflict('Túi bài thi chưa đồng bộ hoặc đã chuyển bước.')
    # All transaction reads must precede writes.
    if event['kind'] == 'attendance':
        for ref, change in references:
            tx.update(ref, {'trang_thai_diem_danh': change['after']})
    elif event['kind'] == 'close':
        tx.update(schedule_ref, {'trang_thai_bai_thi': event['schedule_after'], 'updated_at': event['timestamp']})
        tx.update(bag_ref, {'trang_thai': 'DaThuHoi', 'so_luong_bai': event['papers'], 'updated_at': event['timestamp']})
    else:
        tx.update(schedule_ref, {'trang_thai_bai_thi': 'DaNhanBai', 'updated_at': event['timestamp']})
    tx.create(event_ref, event)
    return event


def submit(schedule, students, actor, *, changes=None, bag=None):
    close = bag is not None
    if not close and len(students) > 499:
        raise AttendanceConflict('Ca thi vượt giới hạn xử lý nguyên tử hiện tại.')
    if not close and (not students or any(changes.get(str(row.pk)) not in ATTENDANCE_STATUSES for row in students)):
        raise AttendanceConflict('Dữ liệu điểm danh không hợp lệ.')
    event = {'event_id': uuid4().hex, 'kind': 'close' if close else 'attendance',
             'schedule_id': schedule.pk, 'schedule_before': schedule.trang_thai_bai_thi,
             'schedule_created': schedule.created_at.isoformat(), 'actor_id': actor.pk,
             'timestamp': timezone.now().isoformat(), 'projected': False,
             'roster': [{'id': row.pk, 'schedule_id': schedule.pk, 'student_id': row.sinh_vien_id,
                         'sbd': row.sbd, 'before': row.trang_thai_diem_danh,
                         'after': row.trang_thai_diem_danh if close else changes[str(row.pk)]} for row in students]}
    if close:
        papers = sum(row.trang_thai_diem_danh != 'Vang' for row in students)
        event.update(bag_id=bag.pk, papers=papers, schedule_after='ChoNhanTKT' if schedule.trang_thai_bai_thi == 'ChuaNhanBai' and papers else 'DaChotCa')
    client = get_firestore_client()
    ref = client.collection(EVENT_COLLECTION).document(event['event_id'])
    return transactional(_write)(client.transaction(), client, ref, event)


def receive_papers(schedule, bag, actor):
    if schedule.trang_thai_bai_thi != 'ChoNhanTKT' or bag.trang_thai != 'DaThuHoi' or bag.so_luong_bai <= 0:
        raise AttendanceConflict('Lịch hoặc túi bài không ở trạng thái chờ nhận.')
    event = {'event_id': uuid4().hex, 'kind': 'receive', 'schedule_id': schedule.pk,
             'schedule_before': schedule.trang_thai_bai_thi, 'schedule_created': schedule.created_at.isoformat(),
             'actor_id': actor.pk, 'timestamp': timezone.now().isoformat(), 'projected': False,
             'roster': [], 'bag_id': bag.pk, 'papers': bag.so_luong_bai}
    client = get_firestore_client()
    return transactional(_write)(client.transaction(), client, client.collection(EVENT_COLLECTION).document(event['event_id']), event)


def project(event):
    with transaction.atomic():
        with connection.cursor() as cursor:
            if connection.vendor == 'sqlite':
                cursor.execute('INSERT OR IGNORE INTO khaothi_native_attendance_receipt(event_id) VALUES (%s)', [event['event_id']])
            else:
                cursor.execute('INSERT INTO khaothi_native_attendance_receipt(event_id) VALUES (%s) ON CONFLICT (event_id) DO NOTHING', [event['event_id']])
            created = cursor.rowcount == 1
        if created:
            if event.get('use_reconciliation') or event['kind'] in ('score_reconcile', 'score_review', 'score_restore', 'score_approval', 'score_publication', 'appeal_intake', 'appeal_withdraw', 'appeal_assignment', 'appeal_grading', 'appeal_approval', 'appeal_publication'):
                from .firestore_reconciliation import project_reconciliation
                project_reconciliation(event)
                transaction.on_commit(lambda: get_firestore_client().collection(EVENT_COLLECTION).document(event['event_id']).update({'projected': True}), robust=True)
                return True
            if event['kind'] == 'score_submit':
                from .firestore_scores import project_scores
                project_scores(event)
                transaction.on_commit(lambda: get_firestore_client().collection(EVENT_COLLECTION).document(event['event_id']).update({'projected': True}), robust=True)
                return True
            if event['kind'] in ('anonymize', 'anonymize_verify', 'anonymize_lock', 'anonymize_modify', 'anonymize_cancel'):
                from .firestore_anonymize import project_bags, project_transition, project_modification
                if event['kind'] == 'anonymize':
                    project_bags(event)
                elif event['kind'] in ('anonymize_modify', 'anonymize_cancel'):
                    project_modification(event)
                else:
                    project_transition(event)
                transaction.on_commit(lambda: get_firestore_client().collection(EVENT_COLLECTION).document(event['event_id']).update({'projected': True}), robust=True)
                return True
            if event['kind'] in ('original_handover', 'handover', 'handover_create'):
                from .firestore_handover import project_handover, project_created_receipt
                if event['kind'] == 'handover_create':
                    project_created_receipt(event)
                else:
                    project_handover(event)
                transaction.on_commit(lambda: get_firestore_client().collection(EVENT_COLLECTION).document(event['event_id']).update({'projected': True}), robust=True)
                return True
            schedule = LichThi.objects.filter(pk=event['schedule_id']).first()
            if not schedule or schedule.created_at != parse_datetime(event['schedule_created']) or schedule.trang_thai_bai_thi != event['schedule_before']:
                raise AttendanceConflict('Lịch thi cục bộ không khớp thao tác Firestore.')
            for change in event['roster']:
                row = DanhSachThiSinh.objects.filter(pk=change['id'], lich_thi=schedule, sinh_vien_id=change['student_id'], sbd=change['sbd']).first()
                if not row or row.trang_thai_diem_danh != change['before']:
                    raise AttendanceConflict('Điểm danh cục bộ không khớp thao tác Firestore.')
                if event['kind'] == 'attendance':
                    row.trang_thai_diem_danh = change['after']
                    row.save(update_fields=['trang_thai_diem_danh'])
            if event['kind'] == 'close':
                if set(DanhSachThiSinh.objects.filter(lich_thi=schedule).values_list('pk', flat=True)) != {row['id'] for row in event['roster']}:
                    raise AttendanceConflict('Danh sách thí sinh cục bộ đã thay đổi sau thao tác chốt ca.')
                bag = TuiBaiThi.objects.filter(pk=event['bag_id'], lich_thi=schedule, trang_thai='ChoThuHoi').first()
                if not bag:
                    raise AttendanceConflict('Túi bài thi cục bộ không khớp thao tác Firestore.')
                timestamp = parse_datetime(event['timestamp'])
                TuiBaiThi.objects.filter(pk=bag.pk).update(trang_thai='DaThuHoi', so_luong_bai=event['papers'], updated_at=timestamp)
                LichThi.objects.filter(pk=schedule.pk).update(trang_thai_bai_thi=event['schedule_after'], updated_at=timestamp)
                action = f'Chốt hoàn tất ca thi {schedule.pk}'
            elif event['kind'] == 'receive':
                if not DanhSachThiSinh.objects.filter(lich_thi=schedule).exists() or not TuiBaiThi.objects.filter(pk=event['bag_id'], lich_thi=schedule, trang_thai='DaThuHoi', so_luong_bai=event['papers']).exists():
                    raise AttendanceConflict('Hồ sơ nhận bài cục bộ không khớp Firestore.')
                LichThi.objects.filter(pk=schedule.pk).update(trang_thai_bai_thi='DaNhanBai', updated_at=parse_datetime(event['timestamp']))
                action = f'Xác nhận đã nhận bài thi {schedule.pk} từ Hội đồng coi thi'
            else:
                action = f'Cập nhật điểm danh lịch thi {schedule.pk}: {len(event["roster"])} thí sinh'
            audit = AuditLog.objects.create(actor_id=event['actor_id'], action=action)
            AuditLog.objects.filter(pk=audit.pk).update(timestamp=parse_datetime(event['timestamp']))
        transaction.on_commit(lambda: get_firestore_client().collection(EVENT_COLLECTION).document(event['event_id']).update({'projected': True}), robust=True)
    return created


def recover_pending(schedule_id=None):
    query = get_firestore_client().collection(EVENT_COLLECTION).where(filter=FieldFilter('projected', '==', False))
    if schedule_id is not None:
        query = query.where(filter=FieldFilter('schedule_id', '==', schedule_id))
    events = [doc.to_dict() for doc in query.stream()]
    for event in sorted(events, key=lambda row: row['timestamp']):
        if schedule_id is None or event['schedule_id'] == schedule_id:
            project(event)
