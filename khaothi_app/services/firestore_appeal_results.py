"""Plan the existing result recalculation without committing its SQL writes."""
from django.db import transaction
from django.db.models import Max

from ..models import (AuditLog, BangDiemHocPhan, CaThi, CauHinhDiemHocPhan, ComponentSheet,
                      ComponentUnlock, DanhSachThiSinh, DiemThanhPhan, DonPhucKhao, GradeAdjustment,
                      GradeVersion, HoSoVangThi, LichThi, LopHocPhan, LopHocPhanSinhVien, SinhVien)
from .firestore_reconciliation import _change
from .firestore_scores import _snapshot
from .results import after_appeal


def _source_checks(event, total):
    course = total.lop_hp
    student = total.sinh_vien_id
    event['checks'].extend((
        _snapshot(LopHocPhan, pk=course.pk, fields=['hoc_phan_id']),
        _snapshot(SinhVien, pk=student, fields=['ma_quy_che_dao_tao']),
        _snapshot(LopHocPhanSinhVien, lop_hp_id=course.pk, sinh_vien_id=student),
        _snapshot(CauHinhDiemHocPhan, hoc_phan_id=course.hoc_phan_id),
        _snapshot(DiemThanhPhan, lop_hp_id=course.pk, sinh_vien_id=student),
    ))
    sheets = _snapshot(ComponentSheet, course_id=course.pk, fields=['sealed_at', 'revision'])
    event['checks'].append(sheets)
    for key in sheets['rows']:
        event['checks'].append(_snapshot(ComponentUnlock, sheet_id=int(key), fields=['status']))
    schedules = _snapshot(LichThi, lop_hp_id=course.pk, fields=['ca_thi_id'])
    event['checks'].append(schedules)
    for key in {row['ca_thi_id'] for row in schedules['rows'].values()} - {None}:
        event['checks'].append(_snapshot(CaThi, pk=key, fields=['ngay_thi']))
    for key in schedules['rows']:
        roster = _snapshot(DanhSachThiSinh, lich_thi_id=key, sinh_vien_id=student)
        event['checks'].append(roster)
        for row_id in roster['rows']:
            for field in ('danh_sach_thi_sinh_id', 'thi_sinh_thay_the_id'):
                event['checks'].append(_snapshot(HoSoVangThi, **{field: int(row_id)},
                    fields=['trang_thai', 'thi_sinh_thay_the_id', 'lich_thi_thay_the_id', 'danh_sach_thi_sinh_id']))


def _result_groups(total_id):
    total = _snapshot(BangDiemHocPhan, pk=total_id)
    versions = _snapshot(GradeVersion, total_id=total_id)
    adjustments = [_snapshot(GradeAdjustment, base_id=int(key)) for key in versions['rows']]
    return [total, versions, *adjustments]


def _rows(groups):
    return {(group['model'], key): data for group in groups for key, data in group['rows'].items()}


def plan(event, actor):
    affected = event.pop('recalculate')
    if not affected:
        return
    total_ids = list(dict.fromkeys(job['total_id'] for job in affected))
    before = []
    for total_id in total_ids:
        total = BangDiemHocPhan.objects.select_related('lop_hp').get(pk=total_id)
        _source_checks(event, total)
        before.extend(_result_groups(total_id))
    event['checks'].extend(before)
    old_rows = _rows(before)
    last_audit = AuditLog.objects.aggregate(last=Max('pk'))['last'] or 0
    # The existing domain operation creates result versions and adjustment requests.
    # Roll back its local savepoint and commit those exact records to Firestore first.
    with transaction.atomic():
        for change in event['changes']:
            if change['model'] == 'DanhSachThiSinh':
                DanhSachThiSinh.objects.filter(pk=change['id']).update(**change['data'])
        for job in affected:
            total = BangDiemHocPhan.objects.get(pk=job['total_id'])
            after_appeal(total, DonPhucKhao.objects.get(pk=job['appeal_id']), actor)
        new_rows = _rows([group for total_id in total_ids for group in _result_groups(total_id)])
        audit_actions = list(AuditLog.objects.filter(pk__gt=last_audit, actor=actor).order_by('pk').values_list('action', flat=True))
        transaction.set_rollback(True)
    models = {model.__name__: model for model in (BangDiemHocPhan, GradeVersion, GradeAdjustment)}
    if old_rows.keys() - new_rows.keys():
        raise ValueError('Kết quả phúc khảo không được xóa lịch sử bảng điểm.')
    for (name, key), data in new_rows.items():
        old = old_rows.get((name, key))
        if old != data:
            _change(event, models[name], int(key), data, new=old is None)
    event['audits'].extend(audit_actions)
