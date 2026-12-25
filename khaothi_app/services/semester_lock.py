"""Protect result sources, including records moved between terms."""

from typing import ClassVar

from django.db.models.signals import pre_delete, pre_save
from rest_framework.exceptions import APIException

from .. import models as m
from .scheduling import semester_code


class ClosedSemester(APIException):
    status_code = 409
    default_detail: ClassVar = {
        "error": "Học kỳ đã đóng. LĐP cần mở lại trước khi thay đổi hồ sơ."
    }


PATHS = {
    m.LopHocPhanSinhVien: ("lop_hp",),
    m.DiemThanhPhan: ("lop_hp",),
    m.BangDiemHocPhan: ("lop_hp",),
    m.ComponentSheet: ("course",),
    m.ComponentUnlock: ("sheet__course",),
    m.EligibilityReview: ("course",),
    m.GradeAdjustment: ("base__total__lop_hp",),
    m.GradeVersion: ("total__lop_hp",),
    m.LichThi: ("lop_hp",),
    m.DanhSachThiSinh: ("lich_thi__lop_hp",),
    m.HoSoVangThi: (
        "danh_sach_thi_sinh__lich_thi__lop_hp",
        "lich_thi_thay_the__lop_hp",
    ),
    m.DonPhucKhao: (
        "lich_thi__lop_hp",
        "ma_phach__thi_sinh__lich_thi__lop_hp",
    ),
}


def guard(sender, instance, using, raw=False, **kwargs):
    if raw:
        return
    closed = set(
        m.SemesterArchive.objects.using(using)
        .filter(reopened_at=None)
        .values_list("year", "term")
    )
    if not closed:
        return

    def check(year, term):
        if (year, semester_code(term)) in closed:
            raise ClosedSemester()

    if sender == m.EligibilityPolicy:
        check(instance.year, instance.semester)
        return
    if sender == m.LopHocPhan:
        check(instance.nam_hoc, instance.hoc_ky)
        ids = {instance.pk}
    else:
        ids = set()
        paths = PATHS[sender]
        if not instance._state.adding:
            ids.update(
                sender.objects.using(using)
                .filter(pk=instance.pk)
                .values_list(*paths)
                .first()
                or ()
            )
        for path in paths:
            first, _, rest = path.partition("__")
            key = getattr(instance, first + "_id")
            if key is None:
                continue
            if not rest:
                ids.add(key)
            else:
                parent = sender._meta.get_field(first).related_model
                ids.update(
                    parent.objects.using(using)
                    .filter(pk=key)
                    .values_list(rest, flat=True)
                )
    for year, term in (
        m.LopHocPhan.objects.using(using)
        .filter(pk__in=ids)
        .values_list("nam_hoc", "hoc_ky")
    ):
        check(year, term)


def register():
    for model in (*PATHS, m.LopHocPhan, m.EligibilityPolicy):
        for signal in (pre_save, pre_delete):
            signal.connect(guard, sender=model, dispatch_uid="khaothi.closed_semester")
