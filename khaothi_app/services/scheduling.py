from django.utils import timezone

from ..models import LichThi, PhanCongCoiThi, GiangVien


def semester_code(value):
    raw = str(value or '').strip()
    key = ''.join(raw.lower().split())
    for prefix in ('họckỳ', 'họckì', 'hocky', 'hk'):
        if key.startswith(prefix):
            key = key[len(prefix):]
            break
    return {'i': '1', 'ii': '2', 'iii': '3', '1': '1', '2': '2', '3': '3'}.get(key, raw)


def overlapping_exams(shift):
    # Adjacent time slots are allowed. Different shift IDs can still overlap.
    return LichThi.objects.filter(
        ca_thi__ngay_thi=shift.ngay_thi,
        ca_thi__gio_bat_dau__lt=shift.gio_ket_thuc,
        ca_thi__gio_ket_thuc__gt=shift.gio_bat_dau,
    )


def available_lecturers():
    return GiangVien.objects.filter(user__role='gv', user__is_active=True)


def busy_invigilators(shift, teachers):
    return PhanCongCoiThi.objects.filter(
        lich_thi__in=overlapping_exams(shift), can_bo__in=teachers, trang_thai='HieuLuc'
    ).exists()


def not_started(day, shift):
    now = timezone.localtime()
    return day > now.date() or (
        day == now.date() and shift.gio_bat_dau > now.time()
    )
