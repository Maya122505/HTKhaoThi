"""Firestore-first appeal intake and case workflow with durable SQL replay."""
from datetime import timezone as utc_timezone
from decimal import Decimal
from uuid import uuid4

from django.utils import timezone
from django.utils.dateparse import parse_datetime

from ..models import (BangDiemHocPhan, BoMon, CaThi, CauHinhThoiGianDotThi, ChiTietGiaoNhan, DanhSachThiSinh,
                      DoiSoatDiem, DonPhucKhao, GiangVien, HocPhan, KyThi, LichThi, LopHocPhan, MaPhach,
                      NhanVien, PhanCongChamThi, PhieuGiaoNhan, SuKienCongSinhVien, TuiPhach, User)
from ..management.commands.firestore_migrate import document_for
from .exam_lock import require_open
from .firestore_attendance import AttendanceConflict
from .firestore_reconciliation import _change, _commit
from .firestore_scores import _snapshot


def _event(actor, kind):
    return {'event_id': uuid4().hex, 'kind': kind, 'timestamp': timezone.now().isoformat(),
            'projected': False, 'actor_id': actor.pk, 'checks': [], 'changes': [], 'audits': []}


def _exam_checks(event, exam):
    if not exam:
        return
    event['checks'].append(_snapshot(LichThi, pk=exam.pk, fields=['lop_hp_id', 'ca_thi_id']))
    if exam.lop_hp_id:
        event['checks'].append(_snapshot(LopHocPhan, pk=exam.lop_hp_id, fields=['hoc_phan_id']))
    if exam.ca_thi_id:
        event['checks'].append(_snapshot(CaThi, pk=exam.ca_thi_id, fields=['ky_thi_id']))
    if exam.ky_thi_id:
        require_open([exam.ky_thi_id])
        ky = exam.ky_thi
        event['checks'].extend((_snapshot(KyThi, pk=ky.pk, fields=['trang_thai', 'nam_hoc', 'hoc_ky', 'dot_thi']),
            _snapshot(CauHinhThoiGianDotThi, nam_hoc=ky.nam_hoc, hoc_ky=ky.hoc_ky, dot_thi=ky.dot_thi or '',
                      fields=['tg_mo_nhan_don_pk', 'tg_khoa_nhan_don_pk', 'han_chot_cham_pk'])))


def _paper_checks(event, code):
    if not code:
        return
    event['checks'].append(_snapshot(MaPhach, pk=code.pk, fields=['tui_phach_id', 'thi_sinh_id']))
    bag = code.tui_phach
    require_open([bag.ky_thi_id])
    event['checks'].append(_snapshot(TuiPhach, pk=bag.pk, fields=['hoc_phan_id', 'ky_thi_id', 'ngay_cong_bo_diem', 'trang_thai']))
    if bag.ky_thi_id:
        event['checks'].append(_snapshot(KyThi, pk=bag.ky_thi_id, fields=['trang_thai']))
    if code.thi_sinh_id:
        event['checks'].append(_snapshot(DanhSachThiSinh, pk=code.thi_sinh_id, fields=['lich_thi_id', 'sinh_vien_id', 'ngay_hoi_phach', 'diem_cuoi_cung']))


def _case_checks(event, case, *, custody=False):
    event['checks'].append(_snapshot(DonPhucKhao, pk=case.pk, full=True))
    _paper_checks(event, case.ma_phach if case.ma_phach_id else None)
    _exam_checks(event, case.effective_lich_thi)
    if custody:
        group = _snapshot(ChiTietGiaoNhan, don_phuc_khao_id=case.pk, fields=['phieu_id', 'don_phuc_khao_id'])
        event['checks'].append(group)
        for key in {row['phieu_id'] for row in group['rows'].values()}:
            event['checks'].append(_snapshot(PhieuGiaoNhan, pk=key, fields=['loai_phieu', 'trang_thai']))


def intake(case, actor, row):
    event = _event(actor, 'appeal_intake')
    _paper_checks(event, case.ma_phach)
    _exam_checks(event, row.lich_thi)
    event['checks'].extend((_snapshot(DonPhucKhao, pk=case.pk),
                            _snapshot(DonPhucKhao, ma_phach_id=case.ma_phach_id),
                            _snapshot(DonPhucKhao, lich_thi_id=row.lich_thi_id, sinh_vien_id=row.sinh_vien_id),
                            _snapshot(MaPhach, thi_sinh_id=row.pk, fields=['tui_phach_id', 'thi_sinh_id'])))
    if case.su_kien_id:
        event['checks'].extend((_snapshot(SuKienCongSinhVien, pk=case.su_kien_id, full=True),
                                _snapshot(DonPhucKhao, su_kien_id=case.su_kien_id)))
    if any(group['rows'] for group in event['checks'] if group['model'] == 'DonPhucKhao'):
        raise AttendanceConflict('Bài thi hoặc mã đơn đã có hồ sơ phúc khảo.')
    case.thoi_diem_nop = case.thoi_diem_nop.astimezone(utc_timezone.utc)
    case.ngay_tao = case.updated_at = parse_datetime(event['timestamp'])
    _change(event, DonPhucKhao, case.pk, document_for(DonPhucKhao, case)[1], new=True)
    event['audits'].append(f'Tiếp nhận phúc khảo {case.pk} cho lịch {row.lich_thi_id}')
    return _commit(event)


def withdraw(case, actor):
    event = _event(actor, 'appeal_withdraw')
    _case_checks(event, case)
    if case.trang_thai != 'ChoXuLy':
        raise AttendanceConflict('Đơn phúc khảo không ở trạng thái chờ rút bài.')
    _change(event, DonPhucKhao, case.pk, {'trang_thai': 'DangXuLy', 'ngay_rut_bai': event['timestamp'], 'updated_at': event['timestamp']})
    event['audits'].append(f'Rút bài phúc khảo {case.pk}')
    return _commit(event)


def assign(validated, actor, faculty):
    event = _event(actor, 'appeal_assignment')
    event['checks'].append(_snapshot(NhanVien, pk=faculty.pk, fields=['user_id', 'khoa_id']))
    for case, grader in validated:
        _case_checks(event, case, custody=case.requires_custody)
        course = case.effective_hoc_phan
        event['checks'].extend((_snapshot(HocPhan, pk=course.pk, fields=['khoa_id', 'bo_mon_id']),
                                _snapshot(GiangVien, pk=grader.pk, fields=['user_id', 'khoa_id', 'bo_mon_id']),
                                _snapshot(User, pk=grader.user_id, fields=['role', 'is_active'])))
        for key in {course.bo_mon_id, grader.bo_mon_id} - {None}:
            event['checks'].append(_snapshot(BoMon, pk=key, fields=['khoa_id']))
        if case.ma_phach_id:
            event['checks'].append(_snapshot(PhanCongChamThi, tui_phach_id=case.ma_phach.tui_phach_id,
                                             giang_vien_id=grader.pk, loai_phan_cong='ChamChinh'))
        _change(event, DonPhucKhao, case.pk, {'nguoi_cham_phuc_khao_id': grader.user_id,
                    'trang_thai': 'DangXuLy', 'updated_at': event['timestamp']})
        event['audits'].append(f'Phân công phúc khảo {case.pk} cho {grader.pk}')
    return _commit(event)


def grade(case, actor):
    event = _event(actor, 'appeal_grading')
    _case_checks(event, case, custody=case.requires_custody)
    values = {'trang_thai': case.trang_thai, 'file_bien_ban': str(case.file_bien_ban) if case.file_bien_ban is not None else None,
              'updated_at': event['timestamp']}
    for field in ('diem_phuc_khao_1', 'diem_phuc_khao_2', 'diem_phuc_khao_cuoi'):
        value = getattr(case, field)
        values[field] = str(Decimal(str(value)).quantize(Decimal('0.01'))) if value is not None else None
    _change(event, DonPhucKhao, case.pk, values)
    event['audits'].append(f'Ghi điểm phúc khảo {case.pk}')
    return _commit(event)


def approve(cases, actor, ordered_ids):
    if len({case.ma_phach_id for case in cases}) != len(cases):
        raise AttendanceConflict('Không thể phê duyệt nhiều đơn của cùng một bài thi trong một lần.')
    event = _event(actor, 'appeal_approval')
    event['recalculate'] = []
    when = event['timestamp']
    for case in cases:
        _case_checks(event, case, custody=case.requires_custody)
        if case.trang_thai != 'DaXuLy' or not case.ma_phach_id or case.diem_phuc_khao_cuoi is None:
            raise AttendanceConflict('Đơn cần có mã phách và điểm cuối trước khi phê duyệt.')
        if case.requires_custody and not case.giao_nhan_chi_tiet.filter(
                phieu__loai_phieu='DVCM_TO_TKT_PHUC_KHAO', phieu__trang_thai='DaHoanTat').exists():
            raise AttendanceConflict(f'Đơn {case.pk} chưa được TKT xác nhận nhận lại bài.')
        point = str(case.diem_phuc_khao_cuoi.quantize(Decimal('0.01')))
        code = case.ma_phach
        if code.thi_sinh_id:
            row = code.thi_sinh
            if not row.ngay_hoi_phach or (case.diem_goc is not None and row.diem_cuoi_cung != case.diem_goc):
                raise AttendanceConflict(f'Đơn {case.pk} chưa hồi phách hoặc điểm gốc đã thay đổi.')
            if row.diem_cuoi_cung != case.diem_phuc_khao_cuoi:
                group = _snapshot(BangDiemHocPhan, lop_hp_id=row.lich_thi.lop_hp_id, sinh_vien_id=row.sinh_vien_id)
                event['checks'].append(group)
                event['recalculate'].extend({'total_id': int(key), 'appeal_id': case.pk} for key in group['rows'])
                _change(event, DanhSachThiSinh, row.pk, {'diem_cuoi_cung': point})
        elif case.requires_custody:
            raise AttendanceConflict('Mã phách thiếu liên kết bài thi.')
        review = _snapshot(DoiSoatDiem, pk=code.pk, full=True)
        event['checks'].append(review)
        values = {'diem_cuoi_cung': point, 'nguoi_doi_soat_id': actor.pk, 'ngay_doi_soat': when,
                  'trang_thai': 'DaPhucKhao', 'updated_at': when}
        if not review['rows']:
            record = DoiSoatDiem(ma_phach=code, created_at=parse_datetime(when), updated_at=parse_datetime(when))
            values = {**document_for(DoiSoatDiem, record)[1], **values}
        _change(event, DoiSoatDiem, code.pk, values, new=not review['rows'])
        _change(event, DonPhucKhao, case.pk, {'trang_thai': 'DaHoanThanh', 'nguoi_duyet_id': actor.pk,
                    'ngay_duyet': when, 'ngay_hoan_thanh': when, 'updated_at': when})
    event['audits'].append('Phê duyệt phuc_khao: ' + ', '.join(ordered_ids))
    from .firestore_appeal_results import plan
    plan(event, actor)
    return _commit(event)


def publish(case, actor, content):
    event = _event(actor, 'appeal_publication')
    _case_checks(event, case)
    if case.trang_thai != 'DaHoanThanh' or case.diem_phuc_khao_cuoi is None or case.ngay_cong_bo:
        raise AttendanceConflict('Đơn chưa đủ điều kiện công bố hoặc đã công bố.')
    _change(event, DonPhucKhao, case.pk, {'ngay_cong_bo': event['timestamp'], 'nguoi_cong_bo_id': actor.pk,
        'noi_dung_cong_bo': content, 'trang_thai': 'DaCongBo', 'updated_at': event['timestamp']})
    event['audits'].append(f'Công bố kết quả phúc khảo {case.pk}')
    return _commit(event)
