"""Native Firestore reconciliation, review requests and paper identity restoration."""
import json
from decimal import Decimal, InvalidOperation
from uuid import uuid4

from django.utils import timezone
from django.utils.dateparse import parse_datetime
from google.cloud.firestore_v1 import transactional

from ..models import AuditLog, BoMon, CaThi, DanhSachThiSinh, DiemThi, DoiSoatDiem, HocPhan, KyThi, LichThi, MaPhach, NhanVien, TuiPhach
from ..management.commands.firestore_migrate import collection_name, document_for, document_id
from .exam_lock import require_open
from .firebase_client import get_firestore_client
from .firestore_attendance import AttendanceConflict, EVENT_COLLECTION
from .firestore_scores import MODELS, _snapshot, _check_cloud, model_for
from .services_tkt import reconciliation_problem, restored_bag, score_stage


def _write(tx, client, event):
    for group in event['checks']:
        _check_cloud(client, tx, group)
    for change in event['changes']:
        model = model_for(change['model'])
        reference = client.collection(collection_name(model)).document(document_id(change['id']))
        if change.get('deleted'):
            tx.delete(reference)
        elif change['new']:
            tx.create(reference, change['data'])
        else:
            tx.update(reference, change['data'])
    tx.create(client.collection(EVENT_COLLECTION).document(event['event_id']), event)
    return event


def _bag_checks(bag):
    require_open([bag.ky_thi_id])
    checks = [_snapshot(TuiPhach, pk=bag.pk, fields=['hoc_phan_id', 'ky_thi_id', 'trang_thai', 'so_luong_bai', 'updated_at',
              'ngay_duyet_khoa', 'nguoi_duyet_khoa_id', 'ngay_duyet_diem', 'nguoi_duyet_diem_id', 'ngay_cong_bo_diem', 'nguoi_cong_bo_diem_id']),
              _snapshot(MaPhach, tui_phach_id=bag.pk, full=True)]
    if bag.ky_thi_id:
        checks.append(_snapshot(KyThi, pk=bag.ky_thi_id, full=True))
    return checks


def _event(bag, actor, kind):
    return {'event_id': uuid4().hex, 'kind': kind, 'timestamp': timezone.now().isoformat(),
            'projected': False, 'actor_id': actor.pk, 'bag_id': bag.pk, 'checks': _bag_checks(bag), 'changes': []}


def _change(event, model, pk, data=None, *, new=False, deleted=False):
    entry = {'model': model.__name__, 'id': pk, 'new': new, 'data': data}
    if deleted:
        entry['deleted'] = True
    event['changes'].append(entry)


def _commit(event):
    if len(event['changes']) + 1 > 500 or len(json.dumps(event, ensure_ascii=False).encode('utf-8')) > 850_000:
        raise AttendanceConflict('Hồ sơ vượt giới hạn xử lý nguyên tử hiện tại.')
    client = get_firestore_client()
    return transactional(_write)(client.transaction(), client, event)


def reconcile(bag, actor, supplied=None):
    if bag.trang_thai != 'ChoKhopDiem':
        raise ValueError('Túi phách chưa ở trạng thái chờ khớp điểm.')
    event = _event(bag, actor, 'score_reconcile')
    codes = event['checks'][1]['rows']
    if not codes:
        raise ValueError('Túi không có mã phách.')
    scores, existing = {}, {}
    for code in codes:
        grade_group = _snapshot(DiemThi, ma_phach_id=code)
        review_group = _snapshot(DoiSoatDiem, pk=code, full=True)
        event['checks'].extend((grade_group, review_group))
        source = {row['lan_cham']: Decimal(row['diem']) for row in grade_group['rows'].values()
                  if row['lan_cham'] in (1, 2) and row['diem'] is not None}
        if set(source) != {1, 2}:
            raise ValueError(f'Chưa đủ điểm cho mã phách {code}.')
        if any(not point.is_finite() or not 0 <= point <= 10 for point in source.values()):
            raise ValueError(f'Điểm của {code} phải trong khoảng 0 đến 10.')
        if supplied is not None:
            row = supplied.get(code)
            try:
                sent = {n: Decimal(str(row[f'lan_{n}'])) for n in (1, 2)}
            except (KeyError, TypeError, InvalidOperation, ValueError):
                raise ValueError(f'Dữ liệu điểm của {code} không hợp lệ.') from None
            if sent != source:
                raise ValueError(f'Điểm đối soát của {code} không khớp điểm đã nộp.')
        scores[code] = source
        existing[code] = review_group['rows'].get(code)
    matched = sum(score[1] == score[2] for score in scores.values())
    result = {'matched': matched, 'mismatched': len(codes) - matched, 'missing': 0}
    complete = result['mismatched'] == 0
    when = event['timestamp']
    for code, score in scores.items():
        old = existing[code]
        state = 'DaDoiSoat' if complete else ('Khop' if score[1] == score[2] else 'Lech')
        if old is None:
            record = DoiSoatDiem(ma_phach_id=code, created_at=parse_datetime(when), updated_at=parse_datetime(when))
            data = document_for(DoiSoatDiem, record)[1]
        else:
            data = dict(old)
        data.update(trang_thai=state, updated_at=when)
        if complete:
            data.update(diem_cuoi_cung=str(score[1].quantize(Decimal('0.01'))), ngay_doi_soat=when)
        _change(event, DoiSoatDiem, code, data, new=old is None)
    state = 'DaDoiChieu' if complete else 'ChoKhopDiem'
    _change(event, TuiPhach, bag.pk, {'trang_thai': state, 'updated_at': when})
    event.update(result=result, state=state, audit=f'Đối soát túi {bag.pk}: {result}')
    return _commit(event)


def request_review(bag, actor):
    event = _event(bag, actor, 'score_review')
    if bag.trang_thai != 'ChoKhopDiem':
        raise AttendanceConflict('Túi không ở trạng thái chờ khớp điểm.')
    for code in event['checks'][1]['rows']:
        group = _snapshot(DoiSoatDiem, pk=code, full=True)
        event['checks'].append(group)
        row = group['rows'].get(code)
        if row and row['trang_thai'] == 'Lech':
            _change(event, DoiSoatDiem, code, {'trang_thai': 'YeuCauRaSoat', 'nguoi_doi_soat_id': actor.pk,
                    'ngay_doi_soat': event['timestamp'], 'updated_at': event['timestamp']})
    count = len(event['changes'])
    if not count:
        raise AttendanceConflict('Không có mã phách lệch điểm chờ yêu cầu rà soát.')
    event.update(result={'count': count}, audit=f'Yêu cầu rà soát {count} mã lệch điểm của túi {bag.pk}')
    return _commit(event)


def restore(bag, actor):
    event = _event(bag, actor, 'score_restore')
    stage = score_stage(bag, restored_bag(bag))
    if stage not in ('DaDoiChieu', 'KhoaDaPheDuyet', 'DaDuyetBangDiem'):
        raise AttendanceConflict('Chỉ được hồi phách sau khi túi đã đối chiếu hợp lệ.')
    codes = list(bag.danh_sach_phach.select_related('thi_sinh__lich_thi__ca_thi', 'doi_soat'))
    if not codes or any(not code.thi_sinh_id for code in codes):
        raise AttendanceConflict('Túi phách thiếu liên kết thí sinh.')
    if any(code.thi_sinh.ngay_hoi_phach for code in codes):
        raise AttendanceConflict('Túi đã hồi phách. Không thể ghi đè điểm đã lưu.')
    problem = reconciliation_problem(bag, codes)
    if problem:
        raise AttendanceConflict(problem)
    schedules = {}
    for code in codes:
        student = code.thi_sinh
        schedules[student.lich_thi_id] = student.lich_thi
        event['checks'].extend((_snapshot(DoiSoatDiem, pk=code.pk, full=True), _snapshot(DanhSachThiSinh, pk=student.pk)))
        _change(event, DanhSachThiSinh, student.pk, {'diem_cuoi_cung': str(code.doi_soat.diem_cuoi_cung),
                'ngay_hoi_phach': event['timestamp'], 'nguoi_hoi_phach_id': actor.pk})
    shifts = {schedule.ca_thi_id: schedule.ca_thi for schedule in schedules.values() if schedule.ca_thi_id}
    exams = {shift.ky_thi_id for shift in shifts.values() if shift.ky_thi_id}
    require_open(exams)
    event['checks'].extend(_snapshot(LichThi, pk=key) for key in schedules)
    event['checks'].extend(_snapshot(CaThi, pk=key) for key in shifts)
    event['checks'].extend(_snapshot(KyThi, pk=key, full=True) for key in exams - {bag.ky_thi_id})
    _change(event, TuiPhach, bag.pk, {'trang_thai': 'DaKhoa' if stage == 'DaDoiChieu' else stage, 'updated_at': event['timestamp']})
    event.update(result={'status': 'success', 'updated': len(codes)}, audit=f'Hồi phách túi {bag.pk}: {len(codes)} thí sinh')
    return _commit(event)


def approve(bags, actor, *, faculty=None, ordered_ids):
    """Keep one transaction for the complete requested approval batch."""
    event = {'event_id': uuid4().hex, 'kind': 'score_approval', 'timestamp': timezone.now().isoformat(),
             'projected': False, 'actor_id': actor.pk, 'checks': [], 'changes': []}
    if faculty is not None:
        event['checks'].append(_snapshot(NhanVien, pk=faculty.pk, fields=['user_id', 'khoa_id']))
    for bag in bags:
        event['checks'].extend(_bag_checks(bag))
        codes = list(bag.danh_sach_phach.select_related('thi_sinh', 'doi_soat'))
        for code in codes:
            event['checks'].append(_snapshot(DoiSoatDiem, pk=code.pk, full=True))
            if code.thi_sinh_id:
                event['checks'].append(_snapshot(DanhSachThiSinh, pk=code.thi_sinh_id, fields=['ngay_hoi_phach']))
        when = event['timestamp']
        if faculty is not None:
            course = bag.hoc_phan
            if not course or (course.bo_mon.khoa_id if course.bo_mon_id else course.khoa_id) != faculty.khoa_id:
                raise AttendanceConflict('Có túi không thuộc khoa.')
            event['checks'].append(_snapshot(HocPhan, pk=course.pk, fields=['bo_mon_id', 'khoa_id']))
            if course.bo_mon_id:
                event['checks'].append(_snapshot(BoMon, pk=course.bo_mon_id, fields=['khoa_id']))
            if score_stage(bag, restored_bag(bag)) != 'DaDoiChieu':
                raise AttendanceConflict('Chỉ duyệt túi đã đối chiếu hợp lệ.')
            values = {'trang_thai': 'KhoaDaPheDuyet', 'nguoi_duyet_khoa_id': actor.pk, 'ngay_duyet_khoa': when}
        else:
            if bag.trang_thai != 'KhoaDaPheDuyet' or bag.ngay_duyet_diem:
                raise AttendanceConflict('Có túi chưa đủ điều kiện phê duyệt.')
            problem = reconciliation_problem(bag, codes)
            if problem:
                raise AttendanceConflict(f'{bag.pk} · {problem}')
            values = {'trang_thai': 'DaDuyetBangDiem', 'nguoi_duyet_diem_id': actor.pk, 'ngay_duyet_diem': when}
        _change(event, TuiPhach, bag.pk, {**values, 'updated_at': when})
    label = 'Khoa phê duyệt túi phách: ' if faculty is not None else 'Phê duyệt diem: '
    event['audit'] = label + ', '.join(ordered_ids)
    return _commit(event)


def publish(bag, actor):
    event = _event(bag, actor, 'score_publication')
    codes = list(bag.danh_sach_phach.select_related('thi_sinh', 'doi_soat'))
    restored = bool(codes) and all(code.thi_sinh_id and code.thi_sinh.ngay_hoi_phach for code in codes)
    if bag.ngay_cong_bo_diem or not restored or score_stage(bag, restored) != 'DaDuyetBangDiem':
        raise AttendanceConflict('Cần bảng điểm đã duyệt, hồi phách đầy đủ và chưa ghi nhận công bố.')
    problem = reconciliation_problem(bag, codes)
    if problem or any(code.thi_sinh.diem_cuoi_cung != code.doi_soat.diem_cuoi_cung for code in codes):
        raise AttendanceConflict(problem or 'Điểm đã hồi phách không khớp kết quả đối soát.')
    for code in codes:
        event['checks'].extend((_snapshot(DoiSoatDiem, pk=code.pk, full=True),
                                _snapshot(DanhSachThiSinh, pk=code.thi_sinh_id, fields=['ngay_hoi_phach', 'diem_cuoi_cung'])))
    _change(event, TuiPhach, bag.pk, {'ngay_cong_bo_diem': event['timestamp'], 'nguoi_cong_bo_diem_id': actor.pk,
                                   'updated_at': event['timestamp']})
    event['audit'] = f'Ghi nhận công bố điểm thi {bag.pk}'
    return _commit(event)


def project_reconciliation(event):
    for group in event['checks']:
        if _snapshot(model_for(group['model']), full=group.get('full', False), fields=group.get('fields'), **group['filters'])['rows'] != group['rows']:
            raise AttendanceConflict('Hồ sơ đối soát cục bộ không khớp Firestore.')
    for change in event['changes']:
        model = model_for(change['model'])
        if change.get('deleted'):
            model.objects.filter(pk=change['id']).delete()
            continue
        values = {key: value for key, value in change['data'].items() if not key.startswith('_')}
        if change['new']:
            model.objects.create(pk=change['id'], **values)
            auto_fields = {
                field.attname: values[field.attname]
                for field in model._meta.concrete_fields
                if field.attname in values and (getattr(field, 'auto_now_add', False) or getattr(field, 'auto_now', False))
            }
            if auto_fields:
                model.objects.filter(pk=change['id']).update(**auto_fields)
        else:
            model.objects.filter(pk=change['id']).update(**values)
    if event.get('recalculate'):
        from ..models import BangDiemHocPhan, DonPhucKhao, User
        from .results import after_appeal
        actor = User.objects.get(pk=event['actor_id'])
        for affected in event['recalculate']:
            total = BangDiemHocPhan.objects.select_for_update().get(pk=affected['total_id'])
            after_appeal(total, DonPhucKhao.objects.get(pk=affected['appeal_id']), actor)
    for action in event.get('audits', [event.get('audit')]):
        if action:
            audit = AuditLog.objects.create(actor_id=event['actor_id'], action=action)
            AuditLog.objects.filter(pk=audit.pk).update(timestamp=parse_datetime(event['timestamp']))
