"""Transactional exam-score submission and replay into the Django projection."""
import json
from decimal import Decimal
from uuid import uuid4

from django.apps import apps
from django.db import connection
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from google.cloud.firestore_v1 import transactional
from google.cloud.firestore_v1.base_query import FieldFilter

from ..models import (AuditLog, CauHinhThoiGianDotThi, DiemThi, DoiSoatDiem,
                      GiangVien, KyThi, MaPhach, PhanCongChamThi, TuiPhach, DanhSachThiSinh, LichThi, CaThi,
                      HocPhan, BoMon, NhanVien, DonPhucKhao, ChiTietGiaoNhan, PhieuGiaoNhan, SuKienCongSinhVien, LopHocPhan, User, BangDiemHocPhan,
                      GradeVersion, GradeAdjustment, SinhVien, LopHocPhanSinhVien, CauHinhDiemHocPhan, ComponentSheet, ComponentUnlock, DiemThanhPhan, HoSoVangThi)
from ..management.commands.firestore_migrate import collection_name, document_for, document_id
from .firebase_client import get_firestore_client
from .firestore_attendance import AttendanceConflict, EVENT_COLLECTION

MODELS = {model.__name__: model for model in (CauHinhThoiGianDotThi, DiemThi, DoiSoatDiem,
          GiangVien, KyThi, MaPhach, PhanCongChamThi, TuiPhach, DanhSachThiSinh, LichThi, CaThi,
          HocPhan, BoMon, NhanVien, DonPhucKhao, ChiTietGiaoNhan, PhieuGiaoNhan, SuKienCongSinhVien, LopHocPhan, User, BangDiemHocPhan,
          GradeVersion, GradeAdjustment, SinhVien, LopHocPhanSinhVien, CauHinhDiemHocPhan, ComponentSheet, ComponentUnlock, DiemThanhPhan, HoSoVangThi)}


def model_for(name):
    model = MODELS.get(name)
    if model is not None:
        return model
    return apps.get_model('khaothi_app', name)


def next_pk(model):
    table = connection.ops.quote_name(model._meta.db_table)
    pk_col = connection.ops.quote_name(model._meta.pk.column)
    with connection.cursor() as cursor:
        cursor.execute(f'SELECT COALESCE(MAX({pk_col}), 0) FROM {table}')
        value = cursor.fetchone()[0] or 0
        if connection.vendor == 'sqlite':
            cursor.execute('SELECT seq FROM sqlite_sequence WHERE name=%s', [model._meta.db_table])
            row = cursor.fetchone()
            if row and row[0] is not None:
                value = max(value, row[0])
    return int(value) + 1
CHECK_FIELDS = {
    'GiangVien': ('user_id',),
    'KyThi': ('nam_hoc', 'hoc_ky', 'dot_thi'),
    'TuiPhach': ('ky_thi_id', 'trang_thai', 'so_luong_bai', 'updated_at'),
    'MaPhach': ('tui_phach_id', 'trang_thai', 'updated_at'),
    'PhanCongChamThi': ('tui_phach_id', 'giang_vien_id', 'loai_phan_cong', 'vai_tro'),
    'CauHinhThoiGianDotThi': ('nam_hoc', 'hoc_ky', 'dot_thi', 'tg_bat_dau_nhap', 'tg_khoa_cong_nhap'),
    'DoiSoatDiem': ('trang_thai', 'updated_at'),
}


def lock_writer():
    if connection.vendor == 'sqlite':
        with connection.cursor() as cursor:
            cursor.execute('UPDATE khaothi_app_tuiphach SET ma_tui=ma_tui WHERE 0')


def _relevant(model, data):
    fields = CHECK_FIELDS.get(model.__name__)
    return {field: data.get(field) for field in fields} if fields else data


def _selected(model, data, full, fields=None):
    if fields is not None:
        return {field: data.get(field) for field in fields}
    return data if full else _relevant(model, data)


def _snapshot(model, *, full=False, fields=None, **filters):
    return {'model': model.__name__, 'filters': filters,
            'full': full, 'fields': fields, 'rows': {key: _selected(model, data, full, fields) for key, data in (document_for(model, row) for row in model.objects.filter(**filters))}}


def _check_cloud(client, tx, group):
    model = model_for(group['model'])
    collection = client.collection(collection_name(model))
    if 'pk' in group['filters']:
        snapshot = collection.document(document_id(group['filters']['pk'])).get(transaction=tx)
        snapshots = [snapshot] if snapshot.exists else []
    else:
        query = collection
        for field, value in group['filters'].items():
            query = query.where(filter=FieldFilter(field, '==', value))
        snapshots = query.stream(transaction=tx)
    actual = {row.to_dict()['_source_pk']: _selected(model, row.to_dict(), group.get('full'), group.get('fields')) for row in snapshots}
    if actual != group['rows']:
        raise AttendanceConflict('Hồ sơ chấm thi đã thay đổi hoặc chưa đồng bộ.')


def _write(tx, client, event):
    for group in event['checks']:
        _check_cloud(client, tx, group)
    scores = client.collection(collection_name(DiemThi))
    for change in event['changes']:
        if change['new'] and scores.document(document_id(change['id'])).get(transaction=tx).exists:
            raise AttendanceConflict('Mã bản ghi điểm đã tồn tại trên Firestore.')
    for change in event['changes']:
        reference = scores.document(document_id(change['id']))
        if change['new']:
            tx.create(reference, change['data'])
        else:
            tx.update(reference, change['data'])
    if event['complete_bag']:
        tx.update(client.collection(collection_name(TuiPhach)).document(document_id(event['bag_id'])),
                  {'trang_thai': 'ChoKhopDiem', 'updated_at': event['timestamp']})
    tx.create(client.collection(EVENT_COLLECTION).document(event['event_id']), event)
    return event


def submit(bag, grader, actor, attempt, validated, *, reviewing):
    from .exam_lock import require_open
    require_open([bag.ky_thi_id])
    now = timezone.now()
    checks = [_snapshot(TuiPhach, pk=bag.pk), _snapshot(GiangVien, pk=grader.pk),
              _snapshot(PhanCongChamThi, tui_phach_id=bag.pk), _snapshot(MaPhach, tui_phach_id=bag.pk)]
    if bag.ky_thi_id:
        exam = bag.ky_thi
        checks.extend([_snapshot(KyThi, pk=exam.pk, full=True), _snapshot(CauHinhThoiGianDotThi,
            nam_hoc=exam.nam_hoc, hoc_ky=exam.hoc_ky, dot_thi=exam.dot_thi or '')])
    codes = checks[3]['rows']
    existing = {}
    for code in codes:
        group = _snapshot(DiemThi, ma_phach_id=code)
        checks.append(group)
        for key, score in group['rows'].items():
            existing[(code, score['lan_cham'])] = (key, score)
    with connection.cursor() as cursor:
        cursor.execute('SELECT COALESCE(MAX(id), 0) FROM khaothi_app_diemthi')
        next_id = cursor.fetchone()[0]
        if connection.vendor == 'sqlite':
            cursor.execute("SELECT seq FROM sqlite_sequence WHERE name='khaothi_app_diemthi'")
            row = cursor.fetchone()
            if row:
                next_id = max(next_id, row[0])
    changes, audits = [], []
    for phach, score in validated:
        old = existing.get((phach.pk, attempt))
        if old and old[1]['can_bo_id'] != grader.pk:
            raise AttendanceConflict('Không thể sửa điểm của người chấm khác.')
        if reviewing:
            review = _snapshot(DoiSoatDiem, pk=phach.pk)
            checks.append(review)
            if not old or not any(row['trang_thai'] == 'YeuCauRaSoat' for row in review['rows'].values()):
                raise AttendanceConflict('Thiếu điểm gốc hoặc yêu cầu rà soát.')
            audits.append(f"Rà soát {bag.pk}, mã {phach.pk}, lần {attempt}: {old[1]['diem']} → {score}")
        if old:
            key = int(old[0])
            data = {**old[1], 'diem': str(score.quantize(Decimal('0.01'))), 'can_bo_id': grader.pk,
                    'nguoi_nhap_id': actor.pk, 'updated_at': now.isoformat()}
        else:
            next_id += 1
            key = next_id
            record = DiemThi(pk=key, ma_phach=phach, lan_cham=attempt, diem=score.quantize(Decimal('0.01')),
                             can_bo=grader, nguoi_nhap=actor, created_at=now, updated_at=now)
            data = document_for(DiemThi, record)[1]
        changes.append({'id': key, 'new': old is None, 'data': data})
        existing[(phach.pk, attempt)] = (str(key), data)
    expected = len(codes)
    submitted = sum(lan == attempt for _, lan in existing)
    complete_bag = bool(expected) and all(sum(lan == n for _, lan in existing) == expected for n in (1, 2))
    if expected and submitted >= expected:
        audits.append(f'Nộp/cập nhật {len(validated)} điểm lần {attempt} cho túi {bag.pk}')
    if len(changes) + 2 > 500 or next_id > 2**63 - 1:
        raise AttendanceConflict('Yêu cầu vượt giới hạn xử lý nguyên tử hiện tại.')
    event = {'event_id': uuid4().hex, 'kind': 'score_submit', 'projected': False,
             'timestamp': now.isoformat(), 'actor_id': actor.pk, 'bag_id': bag.pk,
             'checks': checks, 'changes': changes, 'audits': audits, 'complete_bag': complete_bag,
             'expected': expected, 'submitted': submitted}
    if len(json.dumps(event, ensure_ascii=False).encode('utf-8')) > 850_000:
        raise AttendanceConflict('Hồ sơ điểm vượt kích thước giao dịch hiện tại.')
    client = get_firestore_client()
    return transactional(_write)(client.transaction(), client, event)


def project_scores(event):
    for group in event['checks']:
        if _snapshot(MODELS[group['model']], full=group.get('full', False), fields=group.get('fields'), **group['filters'])['rows'] != group['rows']:
            raise AttendanceConflict('Hồ sơ chấm thi cục bộ không khớp Firestore.')
    when = parse_datetime(event['timestamp'])
    for change in event['changes']:
        data = change['data']
        values = {'ma_phach_id': data['ma_phach_id'], 'lan_cham': data['lan_cham'], 'diem': Decimal(data['diem']),
                  'can_bo_id': data['can_bo_id'], 'nguoi_nhap_id': data['nguoi_nhap_id']}
        if change['new']:
            DiemThi.objects.create(pk=change['id'], **values)
            DiemThi.objects.filter(pk=change['id']).update(created_at=when, updated_at=when)
        else:
            DiemThi.objects.filter(pk=change['id']).update(**values, updated_at=when)
    if event['complete_bag']:
        TuiPhach.objects.filter(pk=event['bag_id']).update(trang_thai='ChoKhopDiem', updated_at=when)
    for action in event['audits']:
        audit = AuditLog.objects.create(actor_id=event['actor_id'], action=action)
        AuditLog.objects.filter(pk=audit.pk).update(timestamp=when)
