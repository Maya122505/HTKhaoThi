from django.db.models import Q

from .faculty_scope import faculty_scope


def appeal_faculty_scope(user):
    """All supported course sources, including incomplete legacy appeals."""
    return (
        faculty_scope('ma_phach__thi_sinh__lich_thi__lop_hp__hoc_phan__', 'nhan_vien__user', user)
        | faculty_scope('lich_thi__lop_hp__hoc_phan__', 'nhan_vien__user', user)
        | faculty_scope('ma_phach__tui_phach__hoc_phan__', 'nhan_vien__user', user)
        | faculty_scope('hoc_phan__', 'nhan_vien__user', user)
    )


def appeal_student_search(value):
    return (
        Q(sinh_vien__ho_ten__icontains=value)
        | Q(sinh_vien__ma_sinh_vien__icontains=value)
        | Q(ma_phach__thi_sinh__sinh_vien__ho_ten__icontains=value)
        | Q(ma_phach__thi_sinh__sinh_vien__ma_sinh_vien__icontains=value)
    )
