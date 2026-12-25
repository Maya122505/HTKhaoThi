"""Protect exam records written through the application's model save/delete paths."""
from django.db import connections
from django.db.models import Q
from django.db.models.signals import pre_delete, pre_save
from rest_framework.exceptions import APIException

from .. import models as db


class ClosedExam(APIException):
    status_code = 409
    default_detail = {'error': 'Kỳ thi đã kết thúc. LĐP cần mở lại kỳ trước khi thay đổi hồ sơ.'}


def require_open(exam_ids, using='default'):
    keys = {key for key in exam_ids if key is not None}
    if not keys:
        return
    exams = db.KyThi.objects.using(using).filter(pk__in=keys).order_by('pk')
    if connections[using].in_atomic_block:
        exams = exams.select_for_update()
    if 'DaKetThuc' in exams.values_list('trang_thai', flat=True):
        raise ClosedExam()


# Follow the actual foreign keys, including both sides of a replacement exam.
PATHS = {
    db.CaThi: ('ky_thi',),
    db.LichThi: ('ca_thi__ky_thi',),
    db.DanhSachThiSinh: ('lich_thi__ca_thi__ky_thi',),
    db.PhanCongCoiThi: ('lich_thi__ca_thi__ky_thi',),
    db.SuCoCoiThi: ('lich_thi__ca_thi__ky_thi',),
    db.BienBanViPham: ('lich_thi__ca_thi__ky_thi',),
    db.YeuCauThayTheCoiThi: ('phan_cong__lich_thi__ca_thi__ky_thi',),
    db.HoSoVangThi: ('danh_sach_thi_sinh__lich_thi__ca_thi__ky_thi', 'lich_thi_thay_the__ca_thi__ky_thi'),
    db.TuiBaiThi: ('lich_thi__ca_thi__ky_thi',),
    db.TuiPhach: ('ky_thi',),
    db.MaPhach: ('tui_phach__ky_thi', 'thi_sinh__lich_thi__ca_thi__ky_thi'),
    db.DiemThi: ('ma_phach__tui_phach__ky_thi',),
    db.DoiSoatDiem: ('ma_phach__tui_phach__ky_thi',),
    db.DonPhucKhao: ('lich_thi__ca_thi__ky_thi', 'ma_phach__tui_phach__ky_thi',
                    'ma_phach__thi_sinh__lich_thi__ca_thi__ky_thi'),
    db.PhanCongChamThi: ('tui_phach__ky_thi', 'don_phuc_khao__lich_thi__ca_thi__ky_thi'),
    db.ChiTietGiaoNhan: ('lich_thi__ca_thi__ky_thi', 'tui_phach__ky_thi', 'don_phuc_khao__lich_thi__ca_thi__ky_thi'),
    db.DeThi: ('ky_thi',),
    db.NopDeThi: ('de_thi__ky_thi',),
    db.RaSoatDeThi: ('de_thi__ky_thi',),
    db.DotInSao: ('de_thi__ky_thi',),
    db.NhatKyInSao: ('dot_in_sao__de_thi__ky_thi',),
}


def guard_record(sender, instance, using, raw=False, **kwargs):
    if raw:
        return
    paths = PATHS[sender]
    ids = set()
    if not instance._state.adding:
        old = sender.objects.using(using).filter(pk=instance.pk).values_list(*paths).first()
        if old:
            ids.update(old)
    for path in paths:
        head, _, tail = path.partition('__')
        key = getattr(instance, head + '_id')
        if key is None:
            continue
        if not tail:
            ids.add(key)
        else:
            parent = sender._meta.get_field(head).related_model
            ids.update(parent.objects.using(using).filter(pk=key).values_list(tail, flat=True))
    require_open(ids, using)


def register():
    for model in PATHS:
        for signal in (pre_save, pre_delete):
            signal.connect(guard_record, sender=model, dispatch_uid='khaothi.closed_exam')
    for signal in (pre_save, pre_delete):
        signal.connect(guard_time_config, sender=db.CauHinhThoiGianDotThi,
                       dispatch_uid='khaothi.closed_exam.time_config')


def guard_time_config(sender, instance, using, raw=False, **kwargs):
    if raw:
        return
    scopes = {(instance.nam_hoc, instance.hoc_ky, instance.dot_thi)}
    if not instance._state.adding:
        previous = sender.objects.using(using).filter(pk=instance.pk).values_list(
            'nam_hoc', 'hoc_ky', 'dot_thi').first()
        if previous:
            scopes.add(previous)
    ids = set()
    for year, term, period in scopes:
        exams = db.KyThi.objects.using(using).filter(nam_hoc=year, hoc_ky=term)
        exams = exams.filter(dot_thi=period) if period else exams.filter(
            Q(dot_thi='') | Q(dot_thi__isnull=True))
        ids.update(exams.values_list('pk', flat=True))
    require_open(ids, using)
