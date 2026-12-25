"""Firestore-first creation of anonymous paper bags and codes."""
import secrets
from uuid import uuid4

from django.utils import timezone
from django.utils.dateparse import parse_datetime
from google.cloud.firestore_v1 import transactional
from google.cloud.firestore_v1.base_query import FieldFilter

from ..models import AuditLog, DanhSachThiSinh, LichThi, MaPhach, TuiBaiThi, TuiPhach, ChiTietGiaoNhan, PhieuGiaoNhan, PhanCongChamThi, DiemThi, DoiSoatDiem, DonPhucKhao
from ..management.commands.firestore_migrate import collection_name, document_id, document_for, firestore_value
from .firebase_client import get_firestore_client
from .firestore_repository import model_from_record
from .firestore_attendance import EVENT_COLLECTION, AttendanceConflict


def _check(snapshot, expected):
    if not snapshot.exists or any(snapshot.to_dict().get(key) != value for key, value in expected.items()):
        raise AttendanceConflict('Hồ sơ làm phách đã thay đổi hoặc chưa đồng bộ.')


def _create(tx, client, event_ref, event):
    writes = []
    codes = client.collection(collection_name(MaPhach))
    roster = client.collection(collection_name(DanhSachThiSinh))
    for item in event['bags']:
        source_ref = client.collection(collection_name(TuiBaiThi)).document(document_id(item['source_id']))
        exam_ref = client.collection(collection_name(LichThi)).document(document_id(item['schedule_id']))
        bag_ref = client.collection(collection_name(TuiPhach)).document(document_id(item['bag']['_source_pk']))
        _check(source_ref.get(transaction=tx), item['source_before'])
        _check(exam_ref.get(transaction=tx), item['schedule_before'])
        bag_snapshot = bag_ref.get(transaction=tx)
        if item['bag_before'] is None:
            if bag_snapshot.exists:
                raise AttendanceConflict('Túi phách đã tồn tại trên Firestore.')
        else:
            _check(bag_snapshot, item['bag_before'])
        if codes.where(filter=FieldFilter('tui_phach_id', '==', item['bag']['_source_pk'])).limit(1).get(transaction=tx):
            raise AttendanceConflict('Túi đã có mã phách.')
        rows = roster.where(filter=FieldFilter('lich_thi_id', '==', item['schedule_id'])).stream(transaction=tx)
        actual = {int(row.to_dict()['_source_pk']): row.to_dict() for row in rows if row.to_dict()['trang_thai_diem_danh'] != 'Vang'}
        if set(actual) != {row['id'] for row in item['roster']}:
            raise AttendanceConflict('Danh sách bài dự thi đã thay đổi.')
        for expected in item['roster']:
            if any(actual[expected['id']].get(key) != value for key, value in expected.items() if key != 'id'):
                raise AttendanceConflict('Thông tin thí sinh làm phách đã thay đổi.')
        for code in item['codes']:
            reference = codes.document(document_id(code['_source_pk']))
            if reference.get(transaction=tx).exists or codes.where(filter=FieldFilter('thi_sinh_id', '==', code['thi_sinh_id'])).limit(1).get(transaction=tx):
                raise AttendanceConflict('Mã phách hoặc bài thi đã tồn tại.')
            writes.append(('create', reference, code))
        if item['bag_before'] is None:
            writes.append(('create', bag_ref, item['bag']))
        else:
            writes.append(('update', bag_ref, {'so_luong_bai': len(item['codes']), 'updated_at': event['timestamp']}))
        writes.extend([('update', source_ref, {'trang_thai': 'DaLamPhach', 'updated_at': event['timestamp']}),
                       ('update', exam_ref, {'trang_thai_bai_thi': 'DaLamPhach', 'updated_at': event['timestamp']})])
    for operation, reference, data in writes:
        getattr(tx, operation)(reference, data)
    tx.create(event_ref, event)
    return event


def create_bags(sources, actor):
    if not sources or len({source.pk for source in sources}) != len(sources):
        raise AttendanceConflict('Danh sách túi bài thi không hợp lệ hoặc bị lặp.')
    now = timezone.now()
    event = {'event_id': uuid4().hex, 'kind': 'anonymize', 'actor_id': actor.pk, 'timestamp': now.isoformat(), 'projected': False, 'bags': []}
    writes = 1
    for source in sources:
        exam = source.lich_thi
        if source.trang_thai != 'DaThuHoi' or exam.trang_thai_bai_thi != 'DaChotCa' or not exam.lop_hp_id:
            raise AttendanceConflict('Túi bài hoặc lịch thi chưa sẵn sàng làm phách.')
        students = list(DanhSachThiSinh.objects.filter(lich_thi=exam).exclude(trang_thai_diem_danh='Vang'))
        if not students or MaPhach.objects.filter(thi_sinh_id__in=[row.pk for row in students]).exists():
            raise AttendanceConflict('Không có bài dự thi hoặc thí sinh đã có mã phách.')
        key = f'TP-{exam.pk}'
        existing = TuiPhach.objects.filter(pk=key).first()
        if existing and existing.danh_sach_phach.exists():
            raise AttendanceConflict(f'Túi phách {key} đã được tạo.')
        bag = existing or TuiPhach(ma_tui=key, hoc_phan_id=exam.lop_hp.hoc_phan_id, ky_thi_id=exam.ky_thi_id, trang_thai='MoiTao', created_at=now)
        before = {field: firestore_value(getattr(existing, field)) for field in ('hoc_phan_id', 'ky_thi_id', 'so_luong_bai', 'trang_thai', 'updated_at', 'created_at')} if existing else None
        bag.so_luong_bai, bag.updated_at = len(students), now
        payload = {'_source_pk': key} if existing else document_for(TuiPhach, bag)[1]
        rows = [MaPhach(ma_phach='PH-' + secrets.token_hex(12).upper(), tui_phach_id=key, thi_sinh_id=row.pk, created_at=now, updated_at=now) for row in students]
        event['bags'].append({'source_id': source.pk, 'schedule_id': exam.pk, 'bag_before': before, 'bag': payload,
                              'source_before': {key: firestore_value(getattr(source, key)) for key in ('lich_thi_id', 'trang_thai', 'so_luong_bai', 'updated_at')},
                              'schedule_before': {key: firestore_value(getattr(exam, key)) for key in ('lop_hp_id', 'ca_thi_id', 'trang_thai_bai_thi', 'updated_at')},
                              'roster': [{'id': row.pk, 'sinh_vien_id': row.sinh_vien_id, 'sbd': row.sbd, 'trang_thai_diem_danh': row.trang_thai_diem_danh} for row in students],
                              'codes': [document_for(MaPhach, row)[1] for row in rows]})
        writes += len(rows) + 3
    if writes > 500:
        raise AttendanceConflict('Yêu cầu vượt số bản ghi có thể ghi nguyên tử. Hãy chia danh sách túi bài.')
    client = get_firestore_client()
    return transactional(_create)(client.transaction(), client, client.collection(EVENT_COLLECTION).document(event['event_id']), event)


def project_bags(event):
    when = parse_datetime(event['timestamp'])
    for item in event['bags']:
        source = TuiBaiThi.objects.filter(pk=item['source_id']).first()
        exam = LichThi.objects.filter(pk=item['schedule_id']).first()
        for record, expected in ((source, item['source_before']), (exam, item['schedule_before'])):
            if not record or any(firestore_value(getattr(record, key)) != value for key, value in expected.items()):
                raise AttendanceConflict('Hồ sơ làm phách cục bộ không khớp Firestore.')
        expected = {row['id']: row for row in item['roster']}
        current = {row.pk: row for row in DanhSachThiSinh.objects.filter(lich_thi=exam).exclude(trang_thai_diem_danh='Vang')}
        if set(current) != set(expected) or any(any(getattr(current[key], field) != value for field, value in row.items() if field != 'id') for key, row in expected.items()):
            raise AttendanceConflict('Danh sách thí sinh cục bộ không khớp Firestore.')
        data = item['bag']
        key = data['_source_pk']
        bag = TuiPhach.objects.filter(pk=key).first()
        if item['bag_before'] is None:
            if bag:
                raise AttendanceConflict('Túi phách cục bộ đã tồn tại.')
            bag = model_from_record(TuiPhach, {**data, 'ma_tui': key})
            bag.save(force_insert=True)
            TuiPhach.objects.filter(pk=key).update(created_at=when, updated_at=when)
        else:
            if not bag or any(firestore_value(getattr(bag, field)) != value for field, value in item['bag_before'].items()):
                raise AttendanceConflict('Túi phách cục bộ đã thay đổi.')
            TuiPhach.objects.filter(pk=key).update(so_luong_bai=len(item['codes']), updated_at=when)
        for data in item['codes']:
            code = model_from_record(MaPhach, {**data, 'ma_phach': data['_source_pk']})
            code.save(force_insert=True)
            MaPhach.objects.filter(pk=code.pk).update(created_at=when, updated_at=when)
        TuiBaiThi.objects.filter(pk=source.pk).update(trang_thai='DaLamPhach', updated_at=when)
        LichThi.objects.filter(pk=exam.pk).update(trang_thai_bai_thi='DaLamPhach', updated_at=when)
        audit = AuditLog.objects.create(actor_id=event['actor_id'], action=f'Tạo túi phách {key}')
        AuditLog.objects.filter(pk=audit.pk).update(timestamp=when)


def _transition(tx, client, event_ref, event):
    bag_ref = client.collection(collection_name(TuiPhach)).document(document_id(event['bag_id']))
    _check(bag_ref.get(transaction=tx), event['bag_before'])
    collection = client.collection(collection_name(MaPhach))
    rows = {doc.to_dict()['_source_pk']: doc.to_dict() for doc in collection.where(filter=FieldFilter('tui_phach_id', '==', event['bag_id'])).stream(transaction=tx)}
    if set(rows) != {row['id'] for row in event['codes']} or any(any(rows[row['id']].get(key) != value for key, value in row['before'].items()) for row in event['codes']):
        raise AttendanceConflict('Danh sách mã phách đã thay đổi hoặc chưa đồng bộ.')
    if event['kind'] == 'anonymize_verify':
        for row in event['codes']:
            tx.update(collection.document(document_id(row['id'])), {'trang_thai': 'DaKiemMa', 'updated_at': event['timestamp']})
    else:
        tx.update(bag_ref, {'trang_thai': 'DaKhoa', 'updated_at': event['timestamp']})
    tx.create(event_ref, event)
    return event


def transition_bag(bag, actor, *, verify=False):
    codes = list(bag.danh_sach_phach.all())
    if bag.trang_thai != 'MoiTao' or not codes or len(codes) != bag.so_luong_bai:
        raise AttendanceConflict('Túi phách chưa đủ điều kiện xử lý.')
    if verify and len(codes) > 499:
        raise AttendanceConflict('Túi vượt giới hạn xử lý nguyên tử hiện tại.')
    event = {'event_id': uuid4().hex, 'kind': 'anonymize_verify' if verify else 'anonymize_lock',
             'actor_id': actor.pk, 'timestamp': timezone.now().isoformat(), 'projected': False, 'bag_id': bag.pk,
             'bag_before': {key: firestore_value(getattr(bag, key)) for key in ('trang_thai', 'so_luong_bai', 'updated_at', 'created_at')},
             'codes': [{'id': row.pk, 'before': {key: firestore_value(getattr(row, key)) for key in ('thi_sinh_id', 'trang_thai', 'updated_at')}} for row in codes]}
    client = get_firestore_client()
    return transactional(_transition)(client.transaction(), client, client.collection(EVENT_COLLECTION).document(event['event_id']), event)


def project_transition(event):
    bag = TuiPhach.objects.filter(pk=event['bag_id']).first()
    if not bag or any(firestore_value(getattr(bag, key)) != value for key, value in event['bag_before'].items()):
        raise AttendanceConflict('Túi phách cục bộ không khớp Firestore.')
    current = {row.pk: row for row in bag.danh_sach_phach.all()}
    if set(current) != {row['id'] for row in event['codes']} or any(any(firestore_value(getattr(current[row['id']], key)) != value for key, value in row['before'].items()) for row in event['codes']):
        raise AttendanceConflict('Danh sách mã phách cục bộ không khớp Firestore.')
    when = parse_datetime(event['timestamp'])
    if event['kind'] == 'anonymize_verify':
        MaPhach.objects.filter(tui_phach=bag).update(trang_thai='DaKiemMa', updated_at=when)
        action = f'Đối chiếu mã phách túi {bag.pk}'
    else:
        TuiPhach.objects.filter(pk=bag.pk).update(trang_thai='DaKhoa', updated_at=when)
        action = f'Khóa túi phách {bag.pk}'
    audit = AuditLog.objects.create(actor_id=event['actor_id'], action=action)
    AuditLog.objects.filter(pk=audit.pk).update(timestamp=when)


def _code_snapshot(row):
    return {'id': row.pk, 'before': {field: firestore_value(getattr(row, field)) for field in ('thi_sinh_id', 'trang_thai', 'updated_at')}}


def _source_change(source, *, adding):
    exam = source.lich_thi
    return {'source_id': source.pk, 'schedule_id': exam.pk,
            'source_before': {field: firestore_value(getattr(source, field)) for field in ('lich_thi_id', 'trang_thai', 'so_luong_bai', 'updated_at')},
            'schedule_before': {field: firestore_value(getattr(exam, field)) for field in ('lop_hp_id', 'ca_thi_id', 'trang_thai_bai_thi', 'updated_at')},
            'source_after': 'DaLamPhach' if adding else 'DaThuHoi', 'schedule_after': 'DaLamPhach' if adding else 'DaChotCa'}


def _local_dependencies(bag):
    codes = bag.danh_sach_phach.all()
    if bag.trang_thai != 'MoiTao' or bag.phan_cong_cham.exists() or bag.giao_nhan_chi_tiet.exclude(phieu__trang_thai='DaHuy').exists() or codes.filter(diem_thi__isnull=False).exists() or codes.filter(doi_soat__isnull=False).exists() or codes.filter(don_phuc_khao__isnull=False).exists():
        raise AttendanceConflict('Túi phách đã có dữ liệu chấm, phúc khảo, đối soát hoặc bàn giao.')


def _modify(tx, client, event_ref, event):
    bag_ref = client.collection(collection_name(TuiPhach)).document(document_id(event['bag_id']))
    _check(bag_ref.get(transaction=tx), event['bag_before'])
    code_collection = client.collection(collection_name(MaPhach))
    actual = {doc.to_dict()['_source_pk']: doc for doc in code_collection.where(filter=FieldFilter('tui_phach_id', '==', event['bag_id'])).stream(transaction=tx)}
    if set(actual) != {row['id'] for row in event['codes_before']}:
        raise AttendanceConflict('Danh sách mã phách đã thay đổi.')
    for row in event['codes_before']:
        _check(actual[row['id']], row['before'])
    assignments = client.collection(collection_name(PhanCongChamThi)).where(filter=FieldFilter('tui_phach_id', '==', event['bag_id'])).limit(1).get(transaction=tx)
    if assignments:
        raise AttendanceConflict('Túi phách đã phân công chấm trên Firestore.')
    details = list(client.collection(collection_name(ChiTietGiaoNhan)).where(filter=FieldFilter('tui_phach_id', '==', event['bag_id'])).stream(transaction=tx))
    for detail in details:
        receipt = client.collection(collection_name(PhieuGiaoNhan)).document(document_id(detail.to_dict()['phieu_id'])).get(transaction=tx)
        if not receipt.exists or receipt.to_dict()['trang_thai'] != 'DaHuy':
            raise AttendanceConflict('Túi còn phiếu bàn giao hiệu lực trên Firestore.')
    if event['kind'] == 'anonymize_cancel' and {int(row.to_dict()['_source_pk']) for row in details} != set(event['canceled_details']):
        raise AttendanceConflict('Chi tiết giao nhận hủy chưa đồng bộ.')
    for key in actual:
        if client.collection(collection_name(DiemThi)).where(filter=FieldFilter('ma_phach_id', '==', key)).limit(1).get(transaction=tx) or client.collection(collection_name(DoiSoatDiem)).document(document_id(key)).get(transaction=tx).exists or client.collection(collection_name(DonPhucKhao)).where(filter=FieldFilter('ma_phach_id', '==', key)).limit(1).get(transaction=tx):
            raise AttendanceConflict('Mã phách đã có hồ sơ điểm hoặc phúc khảo.')
    writes = []
    for item in event['sources']:
        source_ref = client.collection(collection_name(TuiBaiThi)).document(document_id(item['source_id']))
        schedule_ref = client.collection(collection_name(LichThi)).document(document_id(item['schedule_id']))
        _check(source_ref.get(transaction=tx), item['source_before'])
        _check(schedule_ref.get(transaction=tx), item['schedule_before'])
        writes.extend([('update', source_ref, {'trang_thai': item['source_after'], 'updated_at': event['timestamp']}),
                       ('update', schedule_ref, {'trang_thai_bai_thi': item['schedule_after'], 'updated_at': event['timestamp']})])
        if 'roster' in item:
            rows = client.collection(collection_name(DanhSachThiSinh)).where(filter=FieldFilter('lich_thi_id', '==', item['schedule_id'])).stream(transaction=tx)
            current = {int(doc.to_dict()['_source_pk']): doc.to_dict() for doc in rows if doc.to_dict()['trang_thai_diem_danh'] != 'Vang'}
            if set(current) != {row['id'] for row in item['roster']} or any(any(current[row['id']].get(field) != value for field, value in row.items() if field != 'id') for row in item['roster']):
                raise AttendanceConflict('Danh sách bài ghép đã thay đổi.')
    for row in event['new_codes']:
        reference = code_collection.document(document_id(row['_source_pk']))
        if reference.get(transaction=tx).exists or code_collection.where(filter=FieldFilter('thi_sinh_id', '==', row['thi_sinh_id'])).limit(1).get(transaction=tx):
            raise AttendanceConflict('Thí sinh đã có mã phách.')
        writes.append(('create', reference, row))
    for key in event['removed_codes']:
        writes.append(('delete', code_collection.document(document_id(key)), None))
    if event['kind'] == 'anonymize_cancel':
        for detail in details:
            writes.append(('delete', client.collection(collection_name(ChiTietGiaoNhan)).document(document_id(detail.to_dict()['_source_pk'])), None))
        writes.append(('delete', bag_ref, None))
    else:
        writes.append(('update', bag_ref, {'so_luong_bai': event['papers'], 'updated_at': event['timestamp']}))
    for operation, reference, data in writes:
        if operation == 'delete':
            tx.delete(reference)
        else:
            getattr(tx, operation)(reference, data)
    tx.create(event_ref, event)
    return event


def modify_bag(bag, actor, sources, *, previous, selected, cancel=False):
    _local_dependencies(bag)
    current = list(bag.danh_sach_phach.select_related('thi_sinh'))
    now = timezone.now()
    event = {'event_id': uuid4().hex, 'kind': 'anonymize_cancel' if cancel else 'anonymize_modify',
             'actor_id': actor.pk, 'timestamp': now.isoformat(), 'projected': False, 'bag_id': bag.pk,
             'bag_before': {field: firestore_value(getattr(bag, field)) for field in ('trang_thai', 'so_luong_bai', 'updated_at', 'created_at')},
             'codes_before': [_code_snapshot(row) for row in current], 'sources': [], 'new_codes': [],
             'removed_codes': [row.pk for row in current if cancel or (row.thi_sinh_id and row.thi_sinh.lich_thi_id not in selected)],
             'previous': sorted(previous), 'selected': sorted(selected),
             'canceled_details': list(bag.giao_nhan_chi_tiet.values_list('pk', flat=True)) if cancel else []}
    for source in sources:
        exam = source.lich_thi
        if not cancel and exam.pk in previous & selected:
            continue
        adding = not cancel and exam.pk not in previous
        if adding:
            if source.trang_thai != 'DaThuHoi' or exam.trang_thai_bai_thi != 'DaChotCa':
                raise AttendanceConflict('Lịch chưa đủ điều kiện ghép túi.')
            students = list(DanhSachThiSinh.objects.filter(lich_thi=exam).exclude(trang_thai_diem_danh='Vang'))
            if not students or MaPhach.objects.filter(thi_sinh_id__in=[row.pk for row in students]).exists():
                raise AttendanceConflict('Không có bài dự thi hoặc thí sinh đã có mã phách.')
            item = _source_change(source, adding=True)
            item['roster'] = [{'id': row.pk, 'sinh_vien_id': row.sinh_vien_id, 'sbd': row.sbd, 'trang_thai_diem_danh': row.trang_thai_diem_danh} for row in students]
            for student in students:
                code = MaPhach(ma_phach='PH-' + secrets.token_hex(12).upper(), tui_phach=bag, thi_sinh=student, created_at=now, updated_at=now)
                event['new_codes'].append(document_for(MaPhach, code)[1])
        else:
            if source.trang_thai != 'DaLamPhach' or exam.trang_thai_bai_thi != 'DaLamPhach':
                raise AttendanceConflict('Không thể tách hoặc hủy lịch đã chuyển bước.')
            item = _source_change(source, adding=False)
        event['sources'].append(item)
    event['papers'] = len(current) - len(event['removed_codes']) + len(event['new_codes'])
    if 2 + 2 * len(event['sources']) + len(event['new_codes']) + len(event['removed_codes']) + len(event['canceled_details']) > 500:
        raise AttendanceConflict('Yêu cầu vượt giới hạn xử lý nguyên tử hiện tại.')
    client = get_firestore_client()
    return transactional(_modify)(client.transaction(), client, client.collection(EVENT_COLLECTION).document(event['event_id']), event)


def project_modification(event):
    bag = TuiPhach.objects.filter(pk=event['bag_id']).first()
    if not bag or any(firestore_value(getattr(bag, key)) != value for key, value in event['bag_before'].items()):
        raise AttendanceConflict('Túi phách cục bộ không khớp Firestore.')
    _local_dependencies(bag)
    codes = {row.pk: row for row in bag.danh_sach_phach.all()}
    if set(codes) != {row['id'] for row in event['codes_before']} or any(any(firestore_value(getattr(codes[row['id']], key)) != value for key, value in row['before'].items()) for row in event['codes_before']):
        raise AttendanceConflict('Mã phách cục bộ không khớp Firestore.')
    when = parse_datetime(event['timestamp'])
    for item in event['sources']:
        source = TuiBaiThi.objects.filter(pk=item['source_id']).first()
        schedule = LichThi.objects.filter(pk=item['schedule_id']).first()
        for record, expected in ((source, item['source_before']), (schedule, item['schedule_before'])):
            if not record or any(firestore_value(getattr(record, field)) != value for field, value in expected.items()):
                raise AttendanceConflict('Lịch hoặc túi bài cục bộ không khớp Firestore.')
        if 'roster' in item:
            current = {row.pk: row for row in DanhSachThiSinh.objects.filter(lich_thi=schedule).exclude(trang_thai_diem_danh='Vang')}
            if set(current) != {row['id'] for row in item['roster']} or any(any(getattr(current[row['id']], key) != value for key, value in row.items() if key != 'id') for row in item['roster']):
                raise AttendanceConflict('Danh sách bài ghép cục bộ không khớp Firestore.')
        TuiBaiThi.objects.filter(pk=source.pk).update(trang_thai=item['source_after'], updated_at=when)
        LichThi.objects.filter(pk=schedule.pk).update(trang_thai_bai_thi=item['schedule_after'], updated_at=when)
    if event['kind'] == 'anonymize_cancel':
        if set(bag.giao_nhan_chi_tiet.values_list('pk', flat=True)) != set(event['canceled_details']):
            raise AttendanceConflict('Chi tiết giao nhận cục bộ không khớp Firestore.')
        bag.delete()
        action = f"Hủy túi phách {event['bag_id']}"
    else:
        MaPhach.objects.filter(pk__in=event['removed_codes']).delete()
        for data in event['new_codes']:
            code = model_from_record(MaPhach, {**data, 'ma_phach': data['_source_pk']})
            code.save(force_insert=True)
            MaPhach.objects.filter(pk=code.pk).update(created_at=when, updated_at=when)
        TuiPhach.objects.filter(pk=bag.pk).update(so_luong_bai=event['papers'], updated_at=when)
        action = f"Điều chỉnh túi {bag.pk} từ {event['previous']} sang {event['selected']}"
    audit = AuditLog.objects.create(actor_id=event['actor_id'], action=action)
    AuditLog.objects.filter(pk=audit.pk).update(timestamp=when)
