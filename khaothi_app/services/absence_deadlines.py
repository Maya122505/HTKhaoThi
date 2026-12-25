from datetime import timedelta


ABSENCE_SUBMISSION_WORKDAYS = 3
ABSENCE_PRENOTICE_CALENDAR_DAYS = 3


def get_absence_policy():
    from ..models import CauHinhHeThong

    stored = dict(CauHinhHeThong.objects.filter(key__in=(
        'absence_submission_workdays', 'absence_prenotice_calendar_days'
    )).values_list('key', 'value'))
    try:
        after_days = int(stored.get('absence_submission_workdays') or ABSENCE_SUBMISSION_WORKDAYS)
    except (TypeError, ValueError):
        after_days = ABSENCE_SUBMISSION_WORKDAYS
    try:
        before_days = int(stored.get('absence_prenotice_calendar_days') or ABSENCE_PRENOTICE_CALENDAR_DAYS)
    except (TypeError, ValueError):
        before_days = ABSENCE_PRENOTICE_CALENDAR_DAYS
    return {
        'after_workdays': min(max(after_days, 1), 30),
        'before_calendardays': min(max(before_days, 1), 30),
    }


def absence_submission_deadline(exam_date, workdays=None):
    """Return the inclusive filing deadline, counting weekdays after exam date.

    Configured holidays are excluded; the calendar must be maintained from an
    authoritative school or government notice.
    """
    from ..models import NgayNghiLe

    if workdays is None:
        workdays = get_absence_policy()['after_workdays']
    holidays = set(NgayNghiLe.objects.filter(ngay__gt=exam_date).values_list('ngay', flat=True))
    deadline = exam_date
    remaining = workdays
    while remaining:
        deadline += timedelta(days=1)
        if deadline.weekday() < 5 and deadline not in holidays:
            remaining -= 1
    return deadline
