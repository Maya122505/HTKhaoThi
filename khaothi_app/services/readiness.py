"""Read-only catalog and exam preparation checks for staff."""
from django.db.models import Count, Q, Sum

from ..models import KyThi, LichThi, LopHocPhan, PhongThi
from .scheduling import semester_code


def firestore_preparation_report(exam_key=None):
    from collections import Counter, defaultdict
    from ..models import CaThi, DanhSachThiSinh, PhanCongCoiThi, GiangVien, User, LopHocPhanSinhVien, DeThi, DotInSao, NhatKyInSao
    from .firestore_repository import FirestoreRepository
    from .eligibility import decisions_firestore

    def load(model, **filters):
        return FirestoreRepository(model).list(filters=filters or None)

    issues = []

    def add(code, key, message, action='', target=None, review=False):
        issues.append(dict(code=code, key=key, message=message, action=action,
                           target=key if target is None else target, review=review))

    exams = sorted(load(KyThi), key=lambda row: row['_source_pk'])
    exams.sort(key=lambda row: row.get('ngay_bat_dau') or '', reverse=True)
    exam = next((row for row in exams if row['_source_pk'] == exam_key), None)
    if exam_key and not exam:
        return None
    classes = sorted(load(LopHocPhan), key=lambda row: row['_source_pk'])
    rooms = {row['_source_pk']: row for row in load(PhongThi)}
    enrollments = load(LopHocPhanSinhVien)
    enrolled = Counter(row['lop_hp_id'] for row in enrollments)
    eligible = Counter(row['lop_hp_id'] for row in enrollments if row['is_eligible'])
    schedules, scheduled = [], set()
    if exam:
        classes = [row for row in classes if row['nam_hoc'] == exam['nam_hoc'] and semester_code(row['hoc_ky']) == semester_code(exam['hoc_ky'])]
        shifts = {row['_source_pk']: row for row in load(CaThi, ky_thi_id=exam_key)}
        if not shifts:
            add('NO_SHIFT', exam_key, 'Kỳ thi chưa có ca thi.', 'shift')
        schedules = [row for row in load(LichThi) if row['ca_thi_id'] in shifts]
        schedules.sort(key=lambda row: (shifts[row['ca_thi_id']].get('ngay_thi') or '', row['_source_pk']))
        if not schedules:
            add('NO_SCHEDULE', exam_key, 'Chưa lập lịch cho kỳ thi.', 'schedule')
        allowed = {row['_source_pk'] for row in classes}
        scheduled = {row['lop_hp_id'] for row in schedules}
        courses = {row['hoc_phan_id'] for row in classes if row['_source_pk'] in scheduled}
        approved = [row for row in load(DeThi, ky_thi_id=exam_key, trang_thai='DaDuyet') if row['hoc_phan_id'] in courses]
        ready = {row['hoc_phan_id'] for row in approved}
        for key in sorted(courses - ready):
            add('PAPER_MISSING', key, 'Chưa có đề được duyệt gắn với kỳ này. Xác minh hình thức thi.', 'paper', review=True)
        papers = {row['_source_pk']: row for row in approved}
        batches = [row for row in load(DotInSao) if row['de_thi_id'] in papers]
        planned = {papers[row['de_thi_id']]['hoc_phan_id'] for row in batches}
        for key in sorted(ready - planned):
            add('PRINT_UNPLANNED', key, 'Đã duyệt đề, chưa có đợt in. Xác minh nhu cầu in sao.', 'paper', review=True)
        printed = Counter()
        for row in load(NhatKyInSao):
            printed[row['dot_in_sao_id']] += row['so_ban_in']
        for batch in batches:
            key = batch['_source_pk']
            if printed[key] != batch['so_luong_ban_in']:
                add('PRINT_PENDING', key, f"Đợt in đề {batch['de_thi_id']} đã ghi nhận {printed[key]}/{batch['so_luong_ban_in']} bản.", 'paper')
        roster = Counter(row['lich_thi_id'] for row in load(DanhSachThiSinh))
        active_users = {row['_source_pk'] for row in load(User, role='gv', is_active=True)}
        teachers = {row['_source_pk'] for row in load(GiangVien) if row.get('user_id') in active_users}
        staff = defaultdict(set)
        for row in load(PhanCongCoiThi, trang_thai='HieuLuc'):
            if row['can_bo_id'] in teachers:
                staff[row['lich_thi_id']].add(row['can_bo_id'])
        for row in schedules:
            key = row['_source_pk']
            room = rooms[row['phong_thi_id']]
            if row['lop_hp_id'] not in allowed:
                add('CLASS_SCOPE', key, 'Thiếu lớp hoặc lớp khác học kỳ, năm học.', 'roster')
            if not roster[key]:
                add('EMPTY_ROSTER', key, 'Lịch chưa có thí sinh. Kiểm tra cả hồ sơ thi thay thế.', 'roster')
            elif roster[key] != row['so_luong_sv']:
                add('ROSTER_SIZE', key, f"Danh sách có {roster[key]} thí sinh, lịch ghi {row['so_luong_sv']}.", 'roster')
            if room['trang_thai'] != 'KhaDung' or not room['suc_chua'] or roster[key] > room['suc_chua']:
                add('ROOM_INVALID', key, f"Phòng {room['_source_pk']} không khả dụng hoặc thiếu chỗ ({roster[key]} thí sinh, {room['suc_chua']} chỗ).", 'phong-thi', room['_source_pk'])
            if len(staff[key]) != 2:
                add('STAFF', key, f'Có {len(staff[key])}/2 cán bộ coi thi hiệu lực có tài khoản hoạt động.', 'staff' if row['trang_thai_bai_thi'] == 'ChuaNhanBai' else 'roster')
    if not classes:
        add('NO_CLASSES', exam_key or 'Danh mục', 'Chưa có lớp học phần phù hợp.', 'lop-hoc-phan', '')
    effective = decisions_firestore(classes)
    for course in classes:
        key = course['_source_pk']
        ids, block = effective.get(key, (None, ''))
        count = len(ids) if ids is not None else eligible[key]
        optional = bool(exam and key not in scheduled)
        if not enrolled[key]:
            add('NO_ENROLLMENT', key, 'Chưa có đăng ký học phần.', 'dang-ky', review=optional)
        elif block:
            add('ELIGIBILITY', key, block, review=optional or key in scheduled)
        elif not count:
            add('NO_ELIGIBLE', key, 'Không có sinh viên đủ điều kiện dự thi.', 'dang-ky', review=True)
        if not course['giang_vien_id']:
            add('NO_TEACHER', key, 'Chưa gắn giảng viên cho lớp.', 'lop-hoc-phan', review=True)
        if optional and count:
            add('UNSCHEDULED', key, 'Chưa có lịch trong đợt này. Xác minh lớp có tham gia.', 'schedule', review=True)
    available = [row for row in rooms.values() if row['trang_thai'] == 'KhaDung']
    if not any(row['suc_chua'] > 0 for row in available):
        add('NO_ROOM', 'Danh mục', 'Chưa có phòng khả dụng có sức chứa.', 'phong-thi', '')
    if not exam:
        for key in sorted(row['_source_pk'] for row in available if not row['suc_chua']):
            add('CAPACITY', key, 'Phòng khả dụng chưa khai báo sức chứa.', 'phong-thi', review=True)
    return {'exams': [{key: row[key] for key in ('ma_ky_thi', 'ten_ky_thi', 'nam_hoc', 'hoc_ky', 'dot_thi')} for row in exams],
            'classes': len(classes), 'schedules': len(schedules), 'issues': sorted(issues, key=lambda item: item['review'])}


def preparation_report(exam=None):
    issues = []

    def add(code, key, message, action='', target=None, review=False):
        issues.append(dict(code=code, key=key, message=message, action=action,
                           target=key if target is None else target, review=review))

    classes = LopHocPhan.objects.annotate(
        enrolled=Count('sinh_vien_lien_ket'),
        eligible=Count('sinh_vien_lien_ket', filter=Q(sinh_vien_lien_ket__is_eligible=True)),
    ).order_by('pk')
    scheduled = set()
    schedules = []
    if exam:
        classes = classes.filter(nam_hoc=exam.nam_hoc)
        classes = [c for c in classes if semester_code(c.hoc_ky) == semester_code(exam.hoc_ky)]
        if not exam.ca_thi.exists():
            add('NO_SHIFT', exam.pk, 'Kỳ thi chưa có ca thi.', 'shift')
        schedules = list(LichThi.objects.filter(ca_thi__ky_thi=exam).select_related('phong_thi', 'ca_thi').annotate(
            roster=Count('danh_sach_thi_sinh', distinct=True),
            staff=Count('phan_cong_coi_thi__can_bo', distinct=True, filter=Q(
                phan_cong_coi_thi__trang_thai='HieuLuc',
                phan_cong_coi_thi__can_bo__user__is_active=True,
                phan_cong_coi_thi__can_bo__user__role='gv')),
        ).order_by('ca_thi__ngay_thi', 'pk'))
        if not schedules:
            add('NO_SCHEDULE', exam.pk, 'Chưa lập lịch cho kỳ thi.', 'schedule', exam.pk)
        allowed = {c.pk for c in classes}
        # A course may have several classes or several variants of the paper.
        # Report missing evidence once per course, without assuming a print quota.
        scheduled.update(r.lop_hp_id for r in schedules)
        courses = {c.hoc_phan_id for c in classes if c.pk in scheduled}
        approved = exam.de_thi.filter(trang_thai='DaDuyet', hoc_phan_id__in=courses)
        ready = set(approved.values_list('hoc_phan_id', flat=True))
        for key in sorted(courses - ready):
            add('PAPER_MISSING', key, 'Chưa có đề được duyệt gắn với kỳ này. Xác minh hình thức thi.', 'paper', review=True)
        totals = approved.values('hoc_phan_id').annotate(planned=Count('dot_in_sao'))
        for row in totals:
            if not row['planned']:
                add('PRINT_UNPLANNED', row['hoc_phan_id'], 'Đã duyệt đề, chưa có đợt in. Xác minh nhu cầu in sao.', 'paper', review=True)
        from ..models import DotInSao
        for batch in DotInSao.objects.filter(de_thi__in=approved).annotate(printed=Sum('nhat_ky__so_ban_in', default=0)):
            if batch.printed != batch.so_luong_ban_in:
                add('PRINT_PENDING', batch.pk, f'Đợt in đề {batch.de_thi_id} đã ghi nhận {batch.printed}/{batch.so_luong_ban_in} bản.', 'paper')
        for row in schedules:
            room = row.phong_thi
            if row.lop_hp_id not in allowed:
                add('CLASS_SCOPE', row.pk, 'Thiếu lớp hoặc lớp khác học kỳ, năm học.', 'roster')
            if row.ca_thi.ky_thi_id != exam.pk:
                add('SHIFT_SCOPE', row.pk, 'Ca thi khác kỳ với lịch.', 'shift')
            if not row.roster:
                add('EMPTY_ROSTER', row.pk, 'Lịch chưa có thí sinh. Kiểm tra cả hồ sơ thi thay thế.', 'roster')
            elif row.roster != row.so_luong_sv:
                add('ROSTER_SIZE', row.pk, f'Danh sách có {row.roster} thí sinh, lịch ghi {row.so_luong_sv}.', 'roster')
            if room.trang_thai != 'KhaDung' or not room.suc_chua or row.roster > room.suc_chua:
                add('ROOM_INVALID', row.pk, f'Phòng {room.pk} không khả dụng hoặc thiếu chỗ '
                    f'({row.roster} thí sinh, {room.suc_chua} chỗ).', 'phong-thi', room.pk)
            if row.staff != 2:
                add('STAFF', row.pk, f'Có {row.staff}/2 cán bộ coi thi hiệu lực có tài khoản hoạt động.',
                    'staff' if row.trang_thai_bai_thi == 'ChuaNhanBai' else 'roster')

    if not classes:
        add('NO_CLASSES', exam.pk if exam else 'Danh mục', 'Chưa có lớp học phần phù hợp.', 'lop-hoc-phan', '')
    from .eligibility import decisions
    effective = decisions([row.pk for row in classes])
    for course in classes:
        ids, block = effective.get(course.pk, (None, ''))
        if ids is not None:
            course.eligible = len(ids)
        optional = bool(exam and course.pk not in scheduled)
        if not course.enrolled:
            add('NO_ENROLLMENT', course.pk, 'Chưa có đăng ký học phần.', 'dang-ky', review=optional)
        elif block:
            add('ELIGIBILITY', course.pk, block, review=optional or course.pk in scheduled)
        elif not course.eligible:
            add('NO_ELIGIBLE', course.pk, 'Không có sinh viên đủ điều kiện dự thi.', 'dang-ky', review=True)
        if not course.giang_vien_id:
            add('NO_TEACHER', course.pk, 'Chưa gắn giảng viên cho lớp.', 'lop-hoc-phan', review=True)
        if optional and course.eligible:
            add('UNSCHEDULED', course.pk, 'Chưa có lịch trong đợt này. Xác minh lớp có tham gia.', 'schedule', review=True)

    rooms = PhongThi.objects.filter(trang_thai='KhaDung')
    if not rooms.filter(suc_chua__gt=0).exists():
        add('NO_ROOM', 'Danh mục', 'Chưa có phòng khả dụng có sức chứa.', 'phong-thi', '')
    if not exam:
        for key in rooms.filter(suc_chua=0).order_by('pk').values_list('pk', flat=True):
            add('CAPACITY', key, 'Phòng khả dụng chưa khai báo sức chứa.', 'phong-thi', review=True)
    return {
        'exams': list(KyThi.objects.order_by('-ngay_bat_dau', 'pk').values(
            'ma_ky_thi', 'ten_ky_thi', 'nam_hoc', 'hoc_ky', 'dot_thi')),
        'classes': len(classes), 'schedules': len(schedules),
        'issues': sorted(issues, key=lambda item: item['review']),
    }
