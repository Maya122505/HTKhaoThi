"""Firestore transaction for confirmation and rejection of handover receipts."""
from uuid import uuid4

from django.utils import timezone
from django.db import connection
from django.utils.dateparse import parse_datetime
from google.cloud.firestore_v1 import transactional
from google.cloud.firestore_v1.base_query import FieldFilter

from ..models import AuditLog, ChiTietGiaoNhan, LichThi, PhieuGiaoNhan, TuiBaiThi, TuiPhach, DonPhucKhao
from ..management.commands.firestore_migrate import collection_name, document_id, firestore_value, document_for
from .firestore_repository import model_from_record
from .firebase_client import get_firestore_client
from .firestore_attendance import EVENT_COLLECTION, AttendanceConflict


def detail_identity(row):
    return (row['id'], row['lich_thi_id'], row['tui_phach_id'], row['don_phuc_khao_id'])


def _check_target(snapshot, item):
    if not snapshot.exists or any(snapshot.to_dict().get(key) != value for key, value in item['before'].items()):
        raise AttendanceConflict('Đối tượng bàn giao đã thay đổi hoặc chưa đồng bộ.')


def _create_receipt(tx, client, event_ref, event):
    receipt_collection = client.collection(collection_name(PhieuGiaoNhan))
    receipt_ref = receipt_collection.document(document_id(event['receipt_id']))
    if receipt_ref.get(transaction=tx).exists:
        raise AttendanceConflict('Mã phiếu giao nhận đã tồn tại.')
    detail_collection = client.collection(collection_name(ChiTietGiaoNhan))
    detail_refs = []
    for detail, target in zip(event['details_data'], event['targets']):
        model = {'lichthi': LichThi, 'tuiphach': TuiPhach, 'donphuckhao': DonPhucKhao}[target['model']]
        target_ref = client.collection(collection_name(model)).document(document_id(target['id']))
        _check_target(target_ref.get(transaction=tx), target)
        detail_ref = detail_collection.document(document_id(detail['_source_pk']))
        if detail_ref.get(transaction=tx).exists:
            raise AttendanceConflict('Mã chi tiết giao nhận đã tồn tại.')
        for previous in detail_collection.where(filter=FieldFilter(target['field'], '==', target['id'])).stream(transaction=tx):
            prior = receipt_collection.document(document_id(previous.to_dict()['phieu_id'])).get(transaction=tx)
            if prior.exists and prior.to_dict()['loai_phieu'] == event['receipt_data']['loai_phieu'] and prior.to_dict()['trang_thai'] != 'DaHuy':
                raise AttendanceConflict('Đối tượng đã có phiếu bàn giao còn hiệu lực trên Firestore.')
        detail_refs.append((detail_ref, detail))
    tx.create(receipt_ref, event['receipt_data'])
    for reference, detail in detail_refs:
        tx.create(reference, detail)
    tx.create(event_ref, event)
    return event


def create_receipt(receipt, details, actor):
    if len(details) > 498:
        raise AttendanceConflict('Phiếu vượt giới hạn xử lý nguyên tử hiện tại.')
    now = timezone.now()
    receipt.ngay_giao = receipt.updated_at = now
    # Preserve the private storage key; Firebase stores metadata, not files.
    attachment = receipt.bien_ban_giao_nhan
    if attachment and not attachment._committed:
        attachment.save(attachment.name, attachment.file, save=False)
    with connection.cursor() as cursor:
        cursor.execute('SELECT COALESCE(MAX(id), 0) FROM khaothi_app_chitietgiaonhan')
        next_id = cursor.fetchone()[0]
        if connection.vendor == 'sqlite':
            cursor.execute("SELECT seq FROM sqlite_sequence WHERE name='khaothi_app_chitietgiaonhan'")
            row = cursor.fetchone()
            if row:
                next_id = max(next_id, row[0])
    if next_id + len(details) > 2**63 - 1:
        raise AttendanceConflict('Không còn mã chi tiết hợp lệ.')
    targets, detail_data = [], []
    for index, detail in enumerate(details, 1):
        detail.pk = next_id + index
        _, payload = document_for(ChiTietGiaoNhan, detail)
        detail_data.append(payload)
        field = next(key for key in ('lich_thi', 'tui_phach', 'don_phuc_khao') if getattr(detail, key + '_id'))
        related = getattr(detail, field)
        status_field = 'trang_thai_bai_thi' if field == 'lich_thi' else 'trang_thai'
        targets.append({'model': related._meta.model_name, 'id': related.pk, 'field': field + '_id',
                        'before': {key: firestore_value(getattr(related, key)) for key in (status_field, 'updated_at')}})
    _, receipt_data = document_for(PhieuGiaoNhan, receipt)
    event = {'event_id': uuid4().hex, 'kind': 'handover_create', 'receipt_id': receipt.pk, 'actor_id': actor.pk,
             'timestamp': now.isoformat(), 'projected': False, 'receipt_data': receipt_data,
             'details_data': detail_data, 'targets': targets}
    client = get_firestore_client()
    return transactional(_create_receipt)(client.transaction(), client, client.collection(EVENT_COLLECTION).document(event['event_id']), event)


def project_created_receipt(event):
    for item in event['targets']:
        model = {'lichthi': LichThi, 'tuiphach': TuiPhach, 'donphuckhao': DonPhucKhao}[item['model']]
        related = model.objects.filter(pk=item['id']).first()
        if not related or any(firestore_value(getattr(related, key)) != value for key, value in item['before'].items()):
            raise AttendanceConflict('Đối tượng bàn giao cục bộ không khớp Firestore.')
    if PhieuGiaoNhan.objects.filter(pk=event['receipt_id']).exists():
        raise AttendanceConflict('Mã phiếu cục bộ đã tồn tại.')
    data = event['receipt_data']
    receipt = model_from_record(PhieuGiaoNhan, {**data, 'ma_phieu': event['receipt_id']})
    receipt.save(force_insert=True)
    PhieuGiaoNhan.objects.filter(pk=receipt.pk).update(ngay_giao=parse_datetime(data['ngay_giao']), updated_at=parse_datetime(data['updated_at']))
    for data in event['details_data']:
        detail = model_from_record(ChiTietGiaoNhan, {**data, 'id': int(data['_source_pk'])})
        detail.save(force_insert=True)


def _confirm(tx, client, event_ref, event):
    receipt_ref = client.collection(collection_name(PhieuGiaoNhan)).document(document_id(event['receipt_id']))
    receipt = receipt_ref.get(transaction=tx)
    if not receipt.exists:
        raise AttendanceConflict('Phiếu giao nhận chưa đồng bộ.')
    row = receipt.to_dict()
    if (row['loai_phieu'], row['trang_thai'], row['nguoi_giao_id'], row['nguoi_nhan_id'], parse_datetime(row['ngay_giao'])) != (
        event.get('route', 'TKT_TO_TKCT'), 'ChoXacNhan', event['sender_id'], event['actor_id'], parse_datetime(event['created_at'])
    ):
        raise AttendanceConflict('Phiếu giao nhận đã thay đổi hoặc không còn hợp lệ.')
    if (row.get('log_xac_nhan') or '') != event['log_before']:
        raise AttendanceConflict('Nhật ký phiếu giao nhận đã thay đổi.')
    details = client.collection(collection_name(ChiTietGiaoNhan)).where(filter=FieldFilter('phieu_id', '==', event['receipt_id'])).stream(transaction=tx)
    actual = {detail_identity({**doc.to_dict(), 'id': int(doc.to_dict()['_source_pk'])}) for doc in details}
    if actual != {detail_identity(item) for item in event['details']}:
        raise AttendanceConflict('Chi tiết giao nhận đã thay đổi hoặc chưa đồng bộ.')
    references = []
    for item in event.get('schedules', []):
        reference = client.collection(collection_name(LichThi)).document(document_id(item['id']))
        snapshot = reference.get(transaction=tx)
        if not snapshot.exists or snapshot.to_dict()['trang_thai_bai_thi'] != 'DaNhanBai' or parse_datetime(snapshot.to_dict()['created_at']) != parse_datetime(item['created_at']):
            raise AttendanceConflict('Lịch thi không còn ở trạng thái đã nhận bài.')
        bags = list(client.collection(collection_name(TuiBaiThi)).where(filter=FieldFilter('lich_thi_id', '==', item['id'])).stream(transaction=tx))
        collected = any(doc.to_dict()['trang_thai'] == 'DaThuHoi' for doc in bags)
        if collected != item['collected']:
            raise AttendanceConflict('Trạng thái túi bài chưa đồng bộ.')
        references.append((reference, item))
    other_refs = []
    for item in event.get('targets', []):
        model = TuiPhach if item['model'] == 'tuiphach' else DonPhucKhao
        reference = client.collection(collection_name(model)).document(document_id(item['id']))
        snapshot = reference.get(transaction=tx)
        if not snapshot.exists or any(snapshot.to_dict().get(key) != value for key, value in item['before'].items()):
            raise AttendanceConflict('Đối tượng bàn giao đã thay đổi hoặc chưa đồng bộ.')
        other_refs.append((reference, item))
    tx.update(receipt_ref, {'trang_thai': event.get('receipt_after', 'DaHoanTat'), 'nguoi_xac_nhan_id': event['actor_id'],
                            'ngay_xac_nhan': event['timestamp'], 'updated_at': event['timestamp'], 'log_xac_nhan': event['log']})
    for reference, item in references:
        tx.update(reference, {'trang_thai_bai_thi': 'DaChotCa' if item['collected'] else 'DaBanGiao'})
    for reference, item in other_refs:
        if item.get('after_fields'):
            tx.update(reference, item['after_fields'])
        elif item.get('after'):
            tx.update(reference, {'trang_thai': item['after']})
    tx.create(event_ref, event)
    return event


def confirm_original(receipt, schedules, details, actor):
    if len(schedules) > 498:
        raise AttendanceConflict('Phiếu vượt giới hạn xử lý nguyên tử hiện tại.')
    collected = set(TuiBaiThi.objects.filter(lich_thi_id__in=[row.pk for row in schedules], trang_thai='DaThuHoi').values_list('lich_thi_id', flat=True))
    now = timezone.now()
    event = {'event_id': uuid4().hex, 'kind': 'handover', 'receipt_id': receipt.pk,
             'sender_id': receipt.nguoi_giao_id, 'actor_id': actor.pk, 'created_at': receipt.ngay_giao.isoformat(),
             'timestamp': now.isoformat(), 'projected': False,
             'log_before': receipt.log_xac_nhan or '',
             'log': (receipt.log_xac_nhan or '') + f"Đã xác nhận bởi {actor.full_name or actor.username} vào lúc {now.strftime('%Y-%m-%d %H:%M:%S')}.\n",
             'details': [{'id': row.pk, 'lich_thi_id': row.lich_thi_id, 'tui_phach_id': row.tui_phach_id, 'don_phuc_khao_id': row.don_phuc_khao_id} for row in details],
             'schedules': [{'id': row.pk, 'created_at': row.created_at.isoformat(), 'collected': row.pk in collected} for row in schedules]}
    client = get_firestore_client()
    return transactional(_confirm)(client.transaction(), client, client.collection(EVENT_COLLECTION).document(event['event_id']), event)


def confirm_other(receipt, details, actor):
    now = timezone.now()
    targets = []
    appeal_routes = ('TKT_TO_PK', 'TKT_TO_DVCM_PHUC_KHAO', 'DVCM_TO_TKT_PHUC_KHAO')
    seen = set()
    for detail in details:
        target = detail.don_phuc_khao if receipt.loai_phieu in appeal_routes else detail.tui_phach
        if not target or detail.lich_thi_id or bool(detail.tui_phach_id) == bool(detail.don_phuc_khao_id) or target.pk in seen:
            raise AttendanceConflict('Chi tiết phiếu giao nhận không hợp lệ.')
        seen.add(target.pk)
        model = type(target)
        fields = ('hoc_phan_id', 'trang_thai', 'updated_at')
        if model is DonPhucKhao:
            fields = ('ma_phach_id', 'trang_thai', 'updated_at')
        before = {key: firestore_value(getattr(target, key)) for key in fields}
        after = {'TKCT_TO_TKT': 'DaTraVeTKT', 'TKT_TO_DVCM': 'DaGiaoDVCM'}.get(receipt.loai_phieu) if model is TuiPhach else None
        targets.append({'model': model._meta.model_name, 'id': target.pk, 'before': before, 'after': after})
    if sum(bool(item['after']) for item in targets) > 498:
        raise AttendanceConflict('Phiếu vượt giới hạn xử lý nguyên tử hiện tại.')
    event = {'event_id': uuid4().hex, 'kind': 'handover', 'route': receipt.loai_phieu,
             'receipt_id': receipt.pk, 'sender_id': receipt.nguoi_giao_id, 'actor_id': actor.pk,
             'created_at': receipt.ngay_giao.isoformat(), 'timestamp': now.isoformat(), 'projected': False,
             'log_before': receipt.log_xac_nhan or '',
             'log': (receipt.log_xac_nhan or '') + f"Đã xác nhận bởi {actor.full_name or actor.username} vào lúc {now.strftime('%Y-%m-%d %H:%M:%S')}.\n",
             'details': [{'id': row.pk, 'lich_thi_id': row.lich_thi_id, 'tui_phach_id': row.tui_phach_id, 'don_phuc_khao_id': row.don_phuc_khao_id} for row in details],
             'targets': targets}
    client = get_firestore_client()
    return transactional(_confirm)(client.transaction(), client, client.collection(EVENT_COLLECTION).document(event['event_id']), event)


def reject(receipt, actor, reason):
    now = timezone.now()
    targets = []
    if receipt.loai_phieu == 'TKT_TO_DVCM_PHUC_KHAO':
        for appeal in DonPhucKhao.objects.filter(giao_nhan_chi_tiet__phieu=receipt, trang_thai='DangXuLy').distinct():
            before = {key: firestore_value(getattr(appeal, key)) for key in ('trang_thai', 'ngay_rut_bai', 'nguoi_cham_phuc_khao_id', 'updated_at')}
            targets.append({'model': 'donphuckhao', 'id': appeal.pk, 'before': before,
                            'after_fields': {'trang_thai': 'ChoXuLy', 'ngay_rut_bai': None, 'nguoi_cham_phuc_khao_id': None}})
    if len(targets) > 498:
        raise AttendanceConflict('Phiếu vượt giới hạn xử lý nguyên tử hiện tại.')
    event = {'event_id': uuid4().hex, 'kind': 'handover', 'route': receipt.loai_phieu,
             'receipt_after': 'DaHuy', 'receipt_id': receipt.pk, 'sender_id': receipt.nguoi_giao_id,
             'actor_id': actor.pk, 'created_at': receipt.ngay_giao.isoformat(), 'timestamp': now.isoformat(),
             'projected': False, 'log_before': receipt.log_xac_nhan or '',
             'log': (receipt.log_xac_nhan or '') + f'Từ chối bởi {actor.username}: {reason}\n',
             'details': [{'id': row.pk, 'lich_thi_id': row.lich_thi_id, 'tui_phach_id': row.tui_phach_id, 'don_phuc_khao_id': row.don_phuc_khao_id} for row in receipt.chi_tiet.all()],
             'targets': targets}
    client = get_firestore_client()
    return transactional(_confirm)(client.transaction(), client, client.collection(EVENT_COLLECTION).document(event['event_id']), event)


def project_handover(event):
    receipt = PhieuGiaoNhan.objects.filter(pk=event['receipt_id'], loai_phieu=event.get('route', 'TKT_TO_TKCT'), trang_thai='ChoXacNhan',
                                           nguoi_giao_id=event['sender_id'], nguoi_nhan_id=event['actor_id']).first()
    if not receipt or receipt.ngay_giao != parse_datetime(event['created_at']) or (receipt.log_xac_nhan or '') != event['log_before']:
        raise AttendanceConflict('Phiếu giao nhận cục bộ không khớp Firestore.')
    actual = {tuple(row) for row in ChiTietGiaoNhan.objects.filter(phieu=receipt).values_list('pk', 'lich_thi_id', 'tui_phach_id', 'don_phuc_khao_id')}
    if actual != {detail_identity(row) for row in event['details']}:
        raise AttendanceConflict('Chi tiết giao nhận cục bộ không khớp Firestore.')
    for item in event.get('schedules', []):
        schedule = LichThi.objects.filter(pk=item['id'], trang_thai_bai_thi='DaNhanBai').first()
        if not schedule or schedule.created_at != parse_datetime(item['created_at']):
            raise AttendanceConflict('Lịch thi cục bộ không khớp Firestore.')
        if TuiBaiThi.objects.filter(lich_thi=schedule, trang_thai='DaThuHoi').exists() != item['collected']:
            raise AttendanceConflict('Túi bài thi cục bộ không khớp Firestore.')
        LichThi.objects.filter(pk=schedule.pk).update(trang_thai_bai_thi='DaChotCa' if item['collected'] else 'DaBanGiao')
    for item in event.get('targets', []):
        model = TuiPhach if item['model'] == 'tuiphach' else DonPhucKhao
        target = model.objects.filter(pk=item['id']).first()
        if not target or any(firestore_value(getattr(target, key)) != value for key, value in item['before'].items()):
            raise AttendanceConflict('Đối tượng giao nhận cục bộ không khớp Firestore.')
        if item.get('after_fields'):
            model.objects.filter(pk=target.pk).update(**item['after_fields'])
        elif item.get('after'):
            model.objects.filter(pk=target.pk).update(trang_thai=item['after'])
    PhieuGiaoNhan.objects.filter(pk=receipt.pk).update(trang_thai=event.get('receipt_after', 'DaHoanTat'), nguoi_xac_nhan_id=event['actor_id'],
                                                        ngay_xac_nhan=parse_datetime(event['timestamp']), updated_at=parse_datetime(event['timestamp']), log_xac_nhan=event['log'])
    if event.get('receipt_after') == 'DaHuy':
        audit = AuditLog.objects.create(actor_id=event['actor_id'], action=f'Từ chối phiếu giao nhận {receipt.pk}')
        AuditLog.objects.filter(pk=audit.pk).update(timestamp=parse_datetime(event['timestamp']))
