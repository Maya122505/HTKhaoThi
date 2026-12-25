from ..services.scheduling import not_started, overlapping_exams
from django.shortcuts import render
from django.conf import settings
from django.http import FileResponse
from pathlib import Path
from rest_framework.parsers import MultiPartParser, FormParser
from django.utils import timezone
from rest_framework.response import Response
from rest_framework import status
from django.db import transaction, connection, DatabaseError
from ..models import LichThi, DanhSachThiSinh, SinhVien, User, GiangVien, LopHocPhan, HocPhan, SuCoCoiThi, AuditLog, PhanCongCoiThi, YeuCauThayTheCoiThi, TuiBaiThi, HoSoVangThi
from ..services.absence_deadlines import absence_submission_deadline, get_absence_policy
from ..views.views_common import RoleAPIView, ensure_actor_logged_in
from ..services.firestore_repository import FirestoreRepository


def _native_attendance_lock():
    if connection.vendor == 'sqlite':
        with connection.cursor() as cursor:
            cursor.execute('UPDATE khaothi_app_lichthi SET ma_lich_thi=ma_lich_thi WHERE 0')


def _native_attendance_prepare(schedule_id):
    _native_attendance_lock()
    from ..services.firestore_attendance import recover_pending
    recover_pending(schedule_id)


def _native_attendance_error(exc):
    from ..services.firestore_attendance import AttendanceConflict
    transaction.set_rollback(True)
    if isinstance(exc, AttendanceConflict):
        return Response({'error': str(exc)}, status=409)
    return Response({'error': 'Chưa xác nhận được thao tác trên Firestore. Vui lòng tải lại.'}, status=503)


def _user_can_access_exam(user, lich):
    if user.role == 'tkt':
        return True
    return PhanCongCoiThi.objects.filter(lich_thi=lich, can_bo__user=user, trang_thai='HieuLuc').exists()

def tkcoithi_view(request):
    """
    Thư ký Coi thi Portal view.
    """
    ensure_actor_logged_in(request, 'tkt')
    return render(request, 'khaothi_app/tkcoithi/giaodienTKCOITHI.html')


class HoanTatCaThiAPI(RoleAPIView):
    required_roles = ('tkt',)

    @transaction.atomic
    def post(self, request, pk):
        if settings.FIREBASE_NATIVE_ATTENDANCE:
            from ..services.firestore_attendance import AttendanceConflict
            from google.api_core.exceptions import GoogleAPICallError, RetryError
            from ..services.firebase_client import FirebaseConfigurationError
            try:
                _native_attendance_prepare(pk)
            except (AttendanceConflict, DatabaseError, GoogleAPICallError, RetryError, FirebaseConfigurationError, ValueError) as exc:
                return _native_attendance_error(exc)
        lich = LichThi.objects.select_for_update().filter(ma_lich_thi=pk).first()
        if not lich:
            return Response({'error': 'Không tìm thấy lịch thi.'}, status=status.HTTP_404_NOT_FOUND)
        if lich.trang_thai_bai_thi not in ('ChuaNhanBai', 'DaBanGiao'):
            return Response({'error': 'Lịch thi không còn ở trạng thái cho phép chốt ca.'}, status=status.HTTP_409_CONFLICT)
        so_thi_sinh = DanhSachThiSinh.objects.filter(lich_thi=lich).count()
        if so_thi_sinh == 0:
            return Response({'error': 'Không thể chốt ca khi lịch thi chưa có danh sách thí sinh.'}, status=status.HTTP_409_CONFLICT)
        attendance = DanhSachThiSinh.objects.filter(lich_thi=lich).values_list('trang_thai_diem_danh', flat=True)
        if any(value not in ('CoMat', 'Vang', 'ViPham', 'CoMatMuon') for value in attendance):
            return Response({'error': 'Cần xác nhận điểm danh từng thí sinh trước khi chốt ca.'}, status=status.HTTP_409_CONFLICT)
        students_with_violation = DanhSachThiSinh.objects.filter(lich_thi=lich, trang_thai_diem_danh='ViPham').values_list('sinh_vien_id', flat=True)
        reported_students = SuCoCoiThi.objects.filter(lich_thi=lich, loai='vi_pham', sinh_vien_id__in=students_with_violation).values_list('sinh_vien_id', flat=True).distinct()
        if set(students_with_violation) != set(reported_students):
            return Response({'error': 'Mỗi thí sinh được đánh dấu vi phạm cần có biên bản vi phạm trước khi chốt ca.'}, status=status.HTTP_409_CONFLICT)
        tui_bai = TuiBaiThi.objects.select_for_update().filter(lich_thi=lich).first()
        if not tui_bai:
            return Response({'error': 'Chưa có hồ sơ túi bài thi để xác nhận thu hồi.'}, status=status.HTTP_409_CONFLICT)
        if tui_bai.trang_thai != 'ChoThuHoi':
            return Response({'error': 'Túi bài thi không ở trạng thái chờ thu hồi sau ca thi.'}, status=status.HTTP_409_CONFLICT)
        if settings.FIREBASE_NATIVE_ATTENDANCE:
            from ..services.firestore_attendance import submit, project
            try:
                students = list(DanhSachThiSinh.objects.filter(lich_thi=lich))
                project(submit(lich, students, request.user, bag=tui_bai))
            except (AttendanceConflict, DatabaseError, GoogleAPICallError, RetryError, FirebaseConfigurationError, ValueError) as exc:
                return _native_attendance_error(exc)
            return Response({'status': 'success', 'ma_lich_thi': pk})
        tui_bai.trang_thai = 'DaThuHoi'
        tui_bai.so_luong_bai = lich.danh_sach_thi_sinh.exclude(trang_thai_diem_danh='Vang').count()
        tui_bai.save(update_fields=['trang_thai', 'so_luong_bai', 'updated_at'])
        # Legacy DaBanGiao schedules already went through the receipt workflow.
        lich.trang_thai_bai_thi = (
            'ChoNhanTKT' if lich.trang_thai_bai_thi == 'ChuaNhanBai' and tui_bai.so_luong_bai
            else 'DaChotCa'
        )
        lich.save(update_fields=['trang_thai_bai_thi', 'updated_at'])
        AuditLog.objects.create(actor=request.user, action=f'Chốt hoàn tất ca thi {pk}')
        return Response({'status': 'success', 'ma_lich_thi': pk})


class DiemDanhThiSinhAPI(RoleAPIView):
    required_roles = ('tkt', 'gv')

    def get(self, request):
        ma_lich = request.query_params.get('ma_lich_thi')
        if not ma_lich:
            return Response({'error': 'Thiếu mã lịch thi.'}, status=status.HTTP_400_BAD_REQUEST)
        lich = LichThi.objects.filter(pk=ma_lich).first()
        if not lich:
            return Response({'error': 'Không tìm thấy lịch thi.'}, status=status.HTTP_404_NOT_FOUND)
        if not _user_can_access_exam(request.user, lich):
            return Response({'error': 'Bạn không được phân công coi lịch thi này.'}, status=status.HTTP_403_FORBIDDEN)
        if getattr(settings, 'FIREBASE_READS', False):
            rows = FirestoreRepository(DanhSachThiSinh).list(filters={'lich_thi_id': ma_lich})
            students = {r.get('_source_pk'): r for r in FirestoreRepository(SinhVien).list()}
            deadline = absence_submission_deadline(lich.ngay_thi)
            return Response([{
                'id': int(row['_source_pk']) if str(row.get('_source_pk', '')).isdigit() else row.get('_source_pk'),
                'sbd': row.get('sbd'),
                'ma_sinh_vien': row.get('sinh_vien_id'),
                'ho_ten': students.get(row.get('sinh_vien_id'), {}).get('ho_ten'),
                'trang_thai': row.get('trang_thai_diem_danh'),
                'han_nop_ho_so_vang_thi': deadline.isoformat(),
            } for row in sorted(rows, key=lambda item: item.get('sbd') or '')])
        rows = DanhSachThiSinh.objects.filter(lich_thi_id=ma_lich).select_related('sinh_vien').order_by('sbd')
        deadline = absence_submission_deadline(lich.ngay_thi)
        return Response([{
            'id': row.pk, 'sbd': row.sbd, 'ma_sinh_vien': row.sinh_vien.ma_sinh_vien,
            'ho_ten': row.sinh_vien.ho_ten, 'trang_thai': row.trang_thai_diem_danh,
            'han_nop_ho_so_vang_thi': deadline.isoformat(),
        } for row in rows])

    @transaction.atomic
    def post(self, request):
        ma_lich = request.data.get('lich_thi')
        if settings.FIREBASE_NATIVE_ATTENDANCE and ma_lich:
            from ..services.firestore_attendance import AttendanceConflict
            from google.api_core.exceptions import GoogleAPICallError, RetryError
            from ..services.firebase_client import FirebaseConfigurationError
            try:
                _native_attendance_lock()
            except (AttendanceConflict, DatabaseError, GoogleAPICallError, RetryError, FirebaseConfigurationError, ValueError) as exc:
                return _native_attendance_error(exc)
        lich = LichThi.objects.select_for_update().filter(ma_lich_thi=ma_lich).first() if ma_lich else None
        if not lich:
            return Response({'error': 'Thiếu hoặc không tồn tại lịch thi.'}, status=status.HTTP_400_BAD_REQUEST)
        if lich.trang_thai_bai_thi not in ('ChuaNhanBai', 'DaBanGiao'):
            return Response({'error': 'Chỉ được cập nhật điểm danh khi lịch đang chờ chốt ca.'}, status=status.HTTP_409_CONFLICT)
        if not _user_can_access_exam(request.user, lich):
            return Response({'error': 'Bạn không được phân công coi lịch thi này.'}, status=status.HTTP_403_FORBIDDEN)
        if settings.FIREBASE_NATIVE_ATTENDANCE:
            from ..services.firestore_attendance import recover_pending
            try:
                recover_pending(ma_lich)
                lich.refresh_from_db()
            except (AttendanceConflict, DatabaseError, GoogleAPICallError, RetryError, FirebaseConfigurationError, ValueError) as exc:
                return _native_attendance_error(exc)
            if lich.trang_thai_bai_thi not in ('ChuaNhanBai', 'DaBanGiao'):
                return Response({'error': 'Chỉ được cập nhật điểm danh khi lịch đang chờ chốt ca.'}, status=409)
        rows = request.data.get('danh_sach', [])
        if not isinstance(rows, list) or not rows:
            return Response({'error': 'Danh sách điểm danh không được rỗng.'}, status=status.HTTP_400_BAD_REQUEST)
        allowed_statuses = ('CoMat', 'Vang', 'ViPham', 'CoMatMuon')
        if any(not isinstance(row, dict) or not row.get('id') or row.get('trang_thai') not in allowed_statuses for row in rows):
            return Response({'error': 'Dữ liệu điểm danh không hợp lệ.'}, status=status.HTTP_400_BAD_REQUEST)
        student_ids = [str(row['id']) for row in rows]
        if len(set(student_ids)) != len(student_ids):
            return Response({'error': 'Danh sách điểm danh có thí sinh bị lặp.'}, status=status.HTTP_400_BAD_REQUEST)
        students = list(DanhSachThiSinh.objects.select_for_update().filter(pk__in=student_ids, lich_thi_id=ma_lich))
        students_by_id = {str(student.pk): student for student in students}
        if len(students_by_id) != len(student_ids):
            return Response({'error': 'Có thí sinh không thuộc lịch thi đã chọn.'}, status=status.HTTP_404_NOT_FOUND)
        status_by_id = {str(row['id']): row['trang_thai'] for row in rows}
        if settings.FIREBASE_NATIVE_ATTENDANCE:
            from ..services.firestore_attendance import submit, project
            try:
                project(submit(lich, students, request.user, changes=status_by_id))
            except (AttendanceConflict, DatabaseError, GoogleAPICallError, RetryError, FirebaseConfigurationError, ValueError) as exc:
                return _native_attendance_error(exc)
            return Response({'status': 'success', 'updated': len(students)})
        updated = 0
        for student_id, student in students_by_id.items():
            student.trang_thai_diem_danh = status_by_id[student_id]
            student.save(update_fields=['trang_thai_diem_danh'])
            updated += 1
        AuditLog.objects.create(actor=request.user, action=f'Cập nhật điểm danh lịch thi {ma_lich}: {updated} thí sinh')
        return Response({'status': 'success', 'updated': updated})


class HoSoVangThiAPI(RoleAPIView):
    required_roles = ('tkt', 'ldp')

    def get(self, request):
        if getattr(settings, 'FIREBASE_READS', False):
            rows = FirestoreRepository(HoSoVangThi).list()
            rosters = {r.get('_source_pk'): r for r in FirestoreRepository(DanhSachThiSinh).list()}
            students = {r.get('_source_pk'): r for r in FirestoreRepository(SinhVien).list()}
            schedules = {r.get('_source_pk'): r for r in FirestoreRepository(LichThi).list()}
            classes = {r.get('_source_pk'): r for r in FirestoreRepository(LopHocPhan).list()}
            courses = {r.get('_source_pk'): r for r in FirestoreRepository(HocPhan).list()}
            users = {r.get('_source_pk'): r for r in FirestoreRepository(User).list()}
            result = []
            for item in rows:
                roster = rosters.get(item.get('danh_sach_thi_sinh_id'), {})
                schedule = schedules.get(roster.get('lich_thi_id'), {})
                lop = classes.get(schedule.get('lop_hp_id'), {})
                course = courses.get(lop.get('hoc_phan_id'), {})
                creator = users.get(item.get('nguoi_tao_id'), {})
                reviewer = users.get(item.get('nguoi_xet_duyet_id'), {})
                result.append({
                    'id': item.get('_source_pk'), 'ma_lich_thi': roster.get('lich_thi_id'),
                    'lop_hp_id': schedule.get('lop_hp_id'), 'ma_sinh_vien': roster.get('sinh_vien_id'),
                    'ho_ten': students.get(roster.get('sinh_vien_id'), {}).get('ho_ten'),
                    'hoc_phan': course.get('ten_hoc_phan', ''), 'ly_do': item.get('ly_do'),
                    'tep_minh_chung': item.get('tep_minh_chung'), 'hinh_thuc_nop': item.get('hinh_thuc_nop'),
                    'han_nop_ho_so': item.get('han_nop_ho_so'),
                    'han_nop_ho_so_dieu_chinh': item.get('han_nop_ho_so_dieu_chinh'),
                    'ly_do_dieu_chinh_han': item.get('ly_do_dieu_chinh_han'),
                    'co_file_minh_chung': bool(item.get('tep_minh_chung_file')),
                    'trang_thai': item.get('trang_thai'), 'ghi_chu_xet_duyet': item.get('ghi_chu_xet_duyet'),
                    'nguoi_tao': creator.get('full_name') or creator.get('username'),
                    'nguoi_xet_duyet': (reviewer.get('full_name') or reviewer.get('username')) if reviewer else '',
                    'lich_thi_thay_the': item.get('lich_thi_thay_the_id'),
                    'sbd_thay_the': '',
                })
            result.sort(key=lambda row: row.get('id') or 0, reverse=True)
            return Response(result)
        rows = HoSoVangThi.objects.select_related(
            'danh_sach_thi_sinh__sinh_vien', 'danh_sach_thi_sinh__lich_thi__lop_hp__hoc_phan',
            'nguoi_tao', 'nguoi_xet_duyet', 'lich_thi_thay_the', 'thi_sinh_thay_the'
        )
        return Response([{
            'id': item.pk, 'ma_lich_thi': item.danh_sach_thi_sinh.lich_thi_id,
            'lop_hp_id': item.danh_sach_thi_sinh.lich_thi.lop_hp_id,
            'ma_sinh_vien': item.danh_sach_thi_sinh.sinh_vien_id,
            'ho_ten': item.danh_sach_thi_sinh.sinh_vien.ho_ten,
            'hoc_phan': item.danh_sach_thi_sinh.lich_thi.lop_hp.hoc_phan.ten_hoc_phan if item.danh_sach_thi_sinh.lich_thi.lop_hp_id else '',
            'ly_do': item.ly_do, 'tep_minh_chung': item.tep_minh_chung,
            'hinh_thuc_nop': item.hinh_thuc_nop,
            'han_nop_ho_so': item.han_nop_ho_so.isoformat() if item.han_nop_ho_so else None,
            'han_nop_ho_so_dieu_chinh': item.han_nop_ho_so_dieu_chinh,
            'ly_do_dieu_chinh_han': item.ly_do_dieu_chinh_han,
            'co_file_minh_chung': bool(item.tep_minh_chung_file),
            'trang_thai': item.trang_thai, 'ghi_chu_xet_duyet': item.ghi_chu_xet_duyet,
            'nguoi_tao': item.nguoi_tao.full_name or item.nguoi_tao.username,
            'nguoi_xet_duyet': (item.nguoi_xet_duyet.full_name or item.nguoi_xet_duyet.username) if item.nguoi_xet_duyet else '',
            'lich_thi_thay_the': item.lich_thi_thay_the_id,
            'sbd_thay_the': item.thi_sinh_thay_the.sbd if item.thi_sinh_thay_the_id else '',
        } for item in rows.order_by('-ngay_tao')])

    @transaction.atomic
    def post(self, request):
        if request.user.role != 'tkt':
            return Response({'error': 'Chỉ Tổ Khảo thí được ghi nhận hồ sơ vắng thi.'}, status=status.HTTP_403_FORBIDDEN)
        row = DanhSachThiSinh.objects.select_for_update().select_related('lich_thi').filter(pk=request.data.get('danh_sach_thi_sinh')).first()
        reason = request.data.get('ly_do')
        if not row:
            return Response({'error': 'Không tìm thấy thí sinh trong lịch thi.'}, status=status.HTTP_404_NOT_FOUND)
        if row.trang_thai_diem_danh != 'Vang' or row.lich_thi.trang_thai_bai_thi not in ('ChoNhanTKT', 'DaNhanBai', 'DaChotCa', 'DaLamPhach', 'DaTraVe'):
            return Response({'error': 'Chỉ lập hồ sơ cho thí sinh vắng ở ca thi đã chốt.'}, status=status.HTTP_409_CONFLICT)
        policy = get_absence_policy()
        deadline = absence_submission_deadline(row.lich_thi.ngay_thi, policy['after_workdays'])
        if timezone.localdate() > deadline:
            return Response({
                'error': f'Đã quá hạn tiếp nhận hồ sơ. Hạn nộp là {deadline.isoformat()} '
                         f'({policy["after_workdays"]} ngày làm việc sau ngày thi).',
                'han_nop_ho_so': deadline.isoformat(),
            }, status=status.HTTP_409_CONFLICT)
        if not isinstance(reason, str) or not reason.strip():
            return Response({'error': 'Lý do vắng thi là bắt buộc.'}, status=status.HTTP_400_BAD_REQUEST)
        evidence = str(request.data.get('tep_minh_chung') or '').strip()
        if len(evidence) > 255:
            return Response({'error': 'Đường dẫn/tên tệp minh chứng tối đa 255 ký tự.'}, status=status.HTTP_400_BAD_REQUEST)
        def _apply():
            if HoSoVangThi.objects.filter(danh_sach_thi_sinh=row).exists():
                item = HoSoVangThi.objects.select_for_update().filter(danh_sach_thi_sinh=row).first()
                if not item or item.hinh_thuc_nop != 'TruocKyThi' or item.trang_thai not in ('ChoDuyet', 'TuChoi'):
                    return Response({'error': 'Thí sinh đã có hồ sơ xét lý do vắng thi.'}, status=status.HTTP_409_CONFLICT)
                if item.trang_thai == 'TuChoi':
                    item.trang_thai = 'ChoDuyet'
                    item.ghi_chu_xet_duyet = ''
                    item.nguoi_xet_duyet = None
                    item.ngay_xet_duyet = None
                item.hinh_thuc_nop = 'DotXuat'
                item.ly_do = reason.strip()
                item.han_nop_ho_so_dieu_chinh = False
                item.ly_do_dieu_chinh_han = ''
                if evidence:
                    item.tep_minh_chung = evidence
                item.han_nop_ho_so = deadline
                item.save(update_fields=['trang_thai', 'ghi_chu_xet_duyet', 'nguoi_xet_duyet', 'ngay_xet_duyet', 'hinh_thuc_nop', 'ly_do', 'tep_minh_chung', 'han_nop_ho_so', 'han_nop_ho_so_dieu_chinh', 'ly_do_dieu_chinh_han'])
                AuditLog.objects.create(actor=request.user, action=f'Chuyển đăng ký vắng thi {item.pk} thành hồ sơ vắng đột xuất sau ca thi')
                return Response({'id': item.pk, 'trang_thai': item.trang_thai, 'han_nop_ho_so': deadline.isoformat()}, status=status.HTTP_200_OK)
            item = HoSoVangThi.objects.create(
                danh_sach_thi_sinh=row, ly_do=reason.strip(), tep_minh_chung=evidence,
                han_nop_ho_so=deadline, nguoi_tao=request.user,
            )
            AuditLog.objects.create(actor=request.user, action=f'Tạo hồ sơ vắng thi {item.pk} cho {row.sinh_vien_id}')
            return Response({'id': item.pk, 'trang_thai': item.trang_thai, 'han_nop_ho_so': deadline.isoformat()}, status=status.HTTP_201_CREATED)

        if settings.FIREBASE_NATIVE_ABSENCE:
            from .views_common import apply_native_plan
            _, res = apply_native_plan(
                'absence_create',
                request.user,
                tracked=[(HoSoVangThi, {'danh_sach_thi_sinh_id': row.pk})],
                extra_checks=[
                    (DanhSachThiSinh, {'pk': row.pk}, ['trang_thai_diem_danh']),
                    (LichThi, {'pk': row.lich_thi_id}, ['trang_thai_bai_thi']),
                ],
                execute=_apply,
            )
            return res
        return _apply()

    @transaction.atomic
    def put(self, request):
        if request.user.role != 'ldp':
            return Response({'error': 'Chỉ Lãnh đạo phòng được xét hồ sơ.'}, status=status.HTTP_403_FORBIDDEN)
        item = HoSoVangThi.objects.select_for_update().select_related('danh_sach_thi_sinh__lich_thi').filter(pk=request.data.get('id')).first()
        if not item:
            return Response({'error': 'Không tìm thấy hồ sơ.'}, status=status.HTTP_404_NOT_FOUND)
        if item.trang_thai != 'ChoDuyet':
            return Response({'error': 'Hồ sơ đã được xét, không thể xét lại.'}, status=status.HTTP_409_CONFLICT)
        decision = request.data.get('quyet_dinh')
        if decision not in ('ChapNhan', 'TuChoi'):
            return Response({'error': 'Quyết định phải là ChapNhan hoặc TuChoi.'}, status=status.HTTP_400_BAD_REQUEST)
        if decision == 'ChapNhan' and item.hinh_thuc_nop == 'TruocKyThi' and not item.tep_minh_chung_file:
            return Response({'error': 'Cần có tệp minh chứng trước khi chấp nhận đăng ký vắng thi trước ngày thi.'}, status=status.HTTP_409_CONFLICT)
        note = str(request.data.get('ghi_chu_xet_duyet') or '').strip()
        if decision == 'TuChoi' and not note:
            return Response({'error': 'Cần ghi rõ lý do từ chối.'}, status=status.HTTP_400_BAD_REQUEST)
        def _apply():
            cur = HoSoVangThi.objects.select_for_update().get(pk=item.pk)
            cur.trang_thai = decision
            cur.ghi_chu_xet_duyet = note
            cur.nguoi_xet_duyet = request.user
            cur.ngay_xet_duyet = timezone.now()
            cur.save(update_fields=['trang_thai', 'ghi_chu_xet_duyet', 'nguoi_xet_duyet', 'ngay_xet_duyet'])
            AuditLog.objects.create(actor=request.user, action=f'{decision} hồ sơ vắng thi {cur.pk}')
            return Response({'id': cur.pk, 'trang_thai': cur.trang_thai})

        if settings.FIREBASE_NATIVE_ABSENCE:
            from .views_common import apply_native_plan
            _, res = apply_native_plan(
                'absence_review',
                request.user,
                tracked=[(HoSoVangThi, {'pk': item.pk})],
                execute=_apply,
            )
            return res
        return _apply()


class MinhChungVangThiAPI(RoleAPIView):
    required_roles = ('tkt', 'ldp')
    parser_classes = (MultiPartParser, FormParser)

    def get(self, request, pk):
        item = HoSoVangThi.objects.filter(pk=pk).first()
        if not item or not item.tep_minh_chung_file:
            return Response({'error': 'Không tìm thấy tệp minh chứng.'}, status=status.HTTP_404_NOT_FOUND)
        response = FileResponse(item.tep_minh_chung_file.open('rb'), as_attachment=True,
                                filename=Path(item.tep_minh_chung_file.name).name)
        response['X-Content-Type-Options'] = 'nosniff'
        response['Cache-Control'] = 'private, no-store'
        return response

    @transaction.atomic
    def post(self, request, pk):
        if request.user.role != 'tkt':
            return Response({'error': 'Tài khoản không có quyền bổ sung minh chứng.'}, status=status.HTTP_403_FORBIDDEN)
        item = HoSoVangThi.objects.select_for_update().filter(pk=pk).first()
        if not item:
            return Response({'error': 'Không tìm thấy hồ sơ vắng thi.'}, status=status.HTTP_404_NOT_FOUND)
        if item.trang_thai != 'ChoDuyet' or item.nguoi_tao_id != request.user.pk:
            return Response({'error': 'Chỉ người lập hồ sơ được bổ sung tệp khi hồ sơ còn chờ xét.'}, status=status.HTTP_409_CONFLICT)
        uploaded = request.FILES.get('tep_minh_chung')
        if not uploaded:
            return Response({'error': 'Chưa chọn tệp minh chứng.'}, status=status.HTTP_400_BAD_REQUEST)
        if uploaded.size <= 0 or uploaded.size > 10 * 1024 * 1024:
            return Response({'error': 'Tệp phải có dung lượng từ 1 byte đến 10 MB.'}, status=status.HTTP_400_BAD_REQUEST)
        extension = Path(uploaded.name).suffix.lower()
        header = uploaded.read(8)
        uploaded.seek(0)
        valid_signature = ((extension == '.pdf' and header.startswith(b'%PDF-')) or
                           (extension in ('.jpg', '.jpeg') and header.startswith(b'\xff\xd8\xff')) or
                           (extension == '.png' and header.startswith(b'\x89PNG\r\n\x1a\n')))
        if not valid_signature:
            return Response({'error': 'Chỉ nhận tệp PDF, JPG/JPEG hoặc PNG đúng định dạng.'}, status=status.HTTP_400_BAD_REQUEST)
        previous = item.tep_minh_chung_file
        item.tep_minh_chung_file = uploaded
        item.save(update_fields=['tep_minh_chung_file'])
        if previous:
            previous.delete(save=False)
        AuditLog.objects.create(actor=request.user, action=f'Tải lên minh chứng cho hồ sơ vắng thi {item.pk}')
        return Response({'status': 'success', 'co_file_minh_chung': True})


class BoTriThiThayTheAPI(RoleAPIView):
    required_roles = ('tkt',)

    @transaction.atomic
    def post(self, request, pk):
        item = HoSoVangThi.objects.select_for_update().select_related('danh_sach_thi_sinh__lich_thi__lop_hp').filter(pk=pk).first()
        if not item:
            return Response({'error': 'Không tìm thấy hồ sơ.'}, status=status.HTTP_404_NOT_FOUND)
        if item.trang_thai != 'ChapNhan' or item.thi_sinh_thay_the_id:
            return Response({'error': 'Hồ sơ phải được chấp nhận và chưa được bố trí lần khác.'}, status=status.HTTP_409_CONFLICT)
        original = item.danh_sach_thi_sinh
        target = LichThi.objects.select_for_update().filter(pk=request.data.get('lich_thi')).select_related('lop_hp', 'ca_thi').first()
        sbd = str(request.data.get('sbd') or '').strip()
        target_started = target and not not_started(target.ngay_thi, target.ca_thi)
        if (not target or target.pk == original.lich_thi_id or target.lop_hp_id != original.lich_thi.lop_hp_id
                or target.trang_thai_bai_thi != 'ChuaNhanBai' or target_started):
            return Response({'error': 'Lịch thay thế phải cùng lớp học phần, khác lịch gốc, chưa bắt đầu và chưa bàn giao.'}, status=status.HTTP_400_BAD_REQUEST)
        if not sbd or len(sbd) > 50 or DanhSachThiSinh.objects.filter(lich_thi=target, sbd=sbd).exists():
            return Response({'error': 'Số báo danh thay thế không hợp lệ hoặc đã được sử dụng trong lịch.'}, status=status.HTTP_400_BAD_REQUEST)
        if DanhSachThiSinh.objects.filter(lich_thi=target, sinh_vien=original.sinh_vien).exists():
            return Response({'error': 'Sinh viên đã có tên trong danh sách lịch thay thế.'}, status=status.HTTP_409_CONFLICT)
        count = DanhSachThiSinh.objects.filter(lich_thi=target).count()
        if target.phong_thi.trang_thai != 'KhaDung' or count >= target.phong_thi.suc_chua:
            return Response({'error': 'Phòng thi không khả dụng hoặc không còn chỗ.'}, status=409)
        if overlapping_exams(target.ca_thi).filter(danh_sach_thi_sinh__sinh_vien=original.sinh_vien).exists():
            return Response({'error': 'Sinh viên đã có lịch thi trùng khung giờ.'}, status=409)
        bag = TuiBaiThi.objects.select_for_update().filter(lich_thi=target, trang_thai='ChoThuHoi').first()
        if not bag:
            return Response({'error': 'Lịch thay thế chưa có túi bài thi chờ thu hồi.'}, status=409)
        def _apply():
            cur_target = LichThi.objects.select_for_update().get(pk=target.pk)
            cur_bag = TuiBaiThi.objects.select_for_update().get(pk=bag.pk)
            cur_item = HoSoVangThi.objects.select_for_update().get(pk=item.pk)
            replacement = DanhSachThiSinh.objects.create(
                lich_thi=cur_target, sinh_vien=original.sinh_vien, sbd=sbd,
                trang_thai_diem_danh='ChuaDiemDanh', lan_danh_gia=1
            )
            cur_target.so_luong_sv = count + 1
            cur_target.save(update_fields=['so_luong_sv', 'updated_at'])
            cur_bag.so_luong_bai = count + 1
            cur_bag.save(update_fields=['so_luong_bai', 'updated_at'])
            cur_item.lich_thi_thay_the = cur_target
            cur_item.thi_sinh_thay_the = replacement
            cur_item.trang_thai = 'DaBoTriDotKhac'
            cur_item.save(update_fields=['lich_thi_thay_the', 'thi_sinh_thay_the', 'trang_thai'])
            AuditLog.objects.create(actor=request.user, action=f'Bố trí lịch đánh giá khác cho hồ sơ vắng thi {cur_item.pk}; lần đánh giá ghi nhận là 1')
            return Response({'status': 'success', 'ma_lich_thi': cur_target.pk, 'sbd': replacement.sbd, 'lan_danh_gia': replacement.lan_danh_gia}, status=status.HTTP_201_CREATED)

        if settings.FIREBASE_NATIVE_ABSENCE:
            from .views_common import apply_native_plan
            _, res = apply_native_plan(
                'absence_reschedule',
                request.user,
                tracked=[
                    (LichThi, {'pk': target.pk}),
                    (TuiBaiThi, {'pk': bag.pk}),
                    (DanhSachThiSinh, {'lich_thi_id': target.pk}),
                    (HoSoVangThi, {'pk': item.pk}),
                ],
                execute=_apply,
            )
            return res
        return _apply()


class SuCoCoiThiAPI(RoleAPIView):
    required_roles = ('tkt', 'gv')

    def get(self, request):
        if getattr(settings, 'FIREBASE_READS', False):
            rows = FirestoreRepository(SuCoCoiThi).list()
            students = {r.get('_source_pk'): r for r in FirestoreRepository(SinhVien).list()}
            users = {r.get('_source_pk'): r for r in FirestoreRepository(User).list()}
            if request.user.role == 'gv':
                lecturers = {r.get('_source_pk'): r for r in FirestoreRepository(GiangVien).list()}
                assignments = FirestoreRepository(PhanCongCoiThi).list(filters={'trang_thai': 'HieuLuc'})
                allowed = {a.get('lich_thi_id') for a in assignments if a.get('can_bo_id') in {
                    gid for gid, g in lecturers.items() if g.get('user_id') == request.user.pk
                }}
                rows = [row for row in rows if row.get('lich_thi_id') in allowed]
            result = []
            for row in rows:
                student = students.get(row.get('sinh_vien_id'), {})
                creator = users.get(row.get('nguoi_lap_id'), {})
                result.append({
                    'id': row.get('_source_pk'), 'lich_thi': row.get('lich_thi_id'),
                    'sinh_vien': row.get('sinh_vien_id') or '', 'sinh_vien_name': student.get('ho_ten', ''),
                    'loai': row.get('loai'), 'noi_dung': row.get('noi_dung'),
                    'phuong_an_xu_ly': row.get('phuong_an_xu_ly'), 'trang_thai': row.get('trang_thai'),
                    'nguoi_lap': creator.get('full_name') or creator.get('username'),
                    'created_at': row.get('created_at'),
                })
            return Response(sorted(result, key=lambda item: item.get('created_at') or '', reverse=True))
        rows = SuCoCoiThi.objects.select_related('lich_thi', 'sinh_vien', 'nguoi_lap').order_by('-created_at')
        if request.user.role == 'gv':
            rows = rows.filter(lich_thi__phan_cong_coi_thi__can_bo__user=request.user, lich_thi__phan_cong_coi_thi__trang_thai='HieuLuc').distinct()
        return Response([{
            'id': row.pk, 'lich_thi': row.lich_thi_id, 'sinh_vien': row.sinh_vien.ma_sinh_vien if row.sinh_vien else '',
            'sinh_vien_name': row.sinh_vien.ho_ten if row.sinh_vien else '', 'loai': row.loai,
            'noi_dung': row.noi_dung, 'phuong_an_xu_ly': row.phuong_an_xu_ly,
            'trang_thai': row.trang_thai, 'nguoi_lap': row.nguoi_lap.full_name or row.nguoi_lap.username,
            'created_at': row.created_at,
        } for row in rows])

    @transaction.atomic
    def post(self, request):
        lich = LichThi.objects.filter(ma_lich_thi=request.data.get('lich_thi')).first()
        if not lich:
            return Response({'error': 'Không tìm thấy lịch thi.'}, status=status.HTTP_404_NOT_FOUND)
        if not _user_can_access_exam(request.user, lich):
            return Response({'error': 'Bạn không được phân công coi lịch thi này.'}, status=status.HTTP_403_FORBIDDEN)
        if lich.trang_thai_bai_thi not in ('ChuaNhanBai', 'DaBanGiao'):
            return Response({'error': 'Không thể lập biên bản sau khi chốt ca.'}, status=status.HTTP_409_CONFLICT)
        loai = request.data.get('loai')
        noi_dung = request.data.get('noi_dung')
        if loai not in dict(SuCoCoiThi.LOAI_CHOICES) or not isinstance(noi_dung, str) or not noi_dung.strip():
            return Response({'error': 'Loại và nội dung sự cố là bắt buộc.'}, status=status.HTTP_400_BAD_REQUEST)
        student = None
        if request.data.get('sinh_vien'):
            value = str(request.data['sinh_vien']).strip()
            student = SinhVien.objects.filter(ma_sinh_vien=value, lich_thi_tham_gia__lich_thi=lich).first()
            if not student:
                return Response({'error': 'Sinh viên không thuộc danh sách dự thi của lịch đã chọn.'}, status=status.HTTP_400_BAD_REQUEST)

        def _apply():
            incident = SuCoCoiThi.objects.create(
                lich_thi=lich, sinh_vien=student, loai=loai, noi_dung=noi_dung.strip(),
                phuong_an_xu_ly=(request.data.get('phuong_an_xu_ly') or '').strip(), nguoi_lap=request.user,
            )
            AuditLog.objects.create(actor=request.user, action=f'Lập biên bản sự cố {incident.pk} cho lịch {lich.pk}')
            return Response({'status': 'success', 'id': incident.pk}, status=status.HTTP_201_CREATED)

        if settings.FIREBASE_NATIVE_ABSENCE:
            from .views_common import apply_native_plan
            _, res = apply_native_plan(
                'incident_create',
                request.user,
                tracked=[(SuCoCoiThi, {'lich_thi_id': lich.pk})],
                extra_checks=[(LichThi, {'pk': lich.pk}, ['trang_thai_bai_thi'])],
                execute=_apply,
            )
            return res
        return _apply()


class YeuCauThayTheAPI(RoleAPIView):
    required_roles = ('tkt',)

    @transaction.atomic
    def post(self, request):
        assignment = PhanCongCoiThi.objects.select_related('lich_thi', 'can_bo').filter(pk=request.data.get('phan_cong'), trang_thai='HieuLuc').first()
        reason = request.data.get('ly_do')
        if not assignment:
            return Response({'error': 'Không tìm thấy phân công coi thi.'}, status=status.HTTP_404_NOT_FOUND)
        if not isinstance(reason, str) or not reason.strip():
            return Response({'error': 'Lý do thay thế là bắt buộc.'}, status=status.HTTP_400_BAD_REQUEST)
        if YeuCauThayTheCoiThi.objects.filter(phan_cong=assignment, trang_thai='ChoXuLy').exists():
            return Response({'error': 'Phân công này đã có yêu cầu thay thế đang chờ xử lý.'}, status=status.HTTP_409_CONFLICT)

        def _apply():
            request_obj = YeuCauThayTheCoiThi.objects.create(
                phan_cong=assignment, ly_do=reason.strip(), nguoi_lap=request.user,
            )
            AuditLog.objects.create(actor=request.user, action=f'Yêu cầu thay thế coi thi {request_obj.pk} cho phân công {assignment.pk}')
            return Response({'status': 'success', 'id': request_obj.pk, 'trang_thai': request_obj.trang_thai}, status=status.HTTP_201_CREATED)

        if settings.FIREBASE_NATIVE_ABSENCE:
            from .views_common import apply_native_plan
            _, res = apply_native_plan(
                'invigilator_replace_request',
                request.user,
                tracked=[(YeuCauThayTheCoiThi, {'phan_cong_id': assignment.pk})],
                extra_checks=[(PhanCongCoiThi, {'pk': assignment.pk}, ['trang_thai'])],
                execute=_apply,
            )
            return res
        return _apply()

    def get(self, request):
        if getattr(settings, 'FIREBASE_READS', False):
            rows = FirestoreRepository(YeuCauThayTheCoiThi).list()
            assignments = {r.get('_source_pk'): r for r in FirestoreRepository(PhanCongCoiThi).list()}
            lecturers = {r.get('_source_pk'): r for r in FirestoreRepository(GiangVien).list()}
            if request.user.role == 'gv':
                own = {gid for gid, row in lecturers.items() if row.get('user_id') == request.user.pk}
                rows = [row for row in rows if assignments.get(row.get('phan_cong_id'), {}).get('can_bo_id') in own]
            result = []
            for row in rows:
                assignment = assignments.get(row.get('phan_cong_id'), {})
                lecturer = lecturers.get(assignment.get('can_bo_id'), {})
                replacement = lecturers.get(row.get('can_bo_thay_the_id'), {})
                result.append({
                    'id': row.get('_source_pk'), 'giang_vien': assignment.get('can_bo_id'),
                    'can_bo': lecturer.get('ho_ten'), 'lich_thi': assignment.get('lich_thi_id'),
                    'ly_do': row.get('ly_do'), 'trang_thai': row.get('trang_thai'),
                    'can_bo_thay_the': replacement.get('ho_ten', ''),
                    'ghi_chu_xu_ly': row.get('ghi_chu_xu_ly'),
                })
            return Response(sorted(result, key=lambda item: item.get('id') or 0, reverse=True))
        rows = YeuCauThayTheCoiThi.objects.select_related('phan_cong__can_bo', 'phan_cong__lich_thi').order_by('-created_at')
        if request.user.role == 'gv':
            rows = rows.filter(phan_cong__can_bo__user=request.user)
        return Response([{
            'id': row.pk, 'giang_vien': row.phan_cong.can_bo.ma_giang_vien,
            'can_bo': row.phan_cong.can_bo.ho_ten, 'lich_thi': row.phan_cong.lich_thi_id,
            'ly_do': row.ly_do, 'trang_thai': row.trang_thai,
            'can_bo_thay_the': row.can_bo_thay_the.ho_ten if row.can_bo_thay_the else '',
            'ghi_chu_xu_ly': row.ghi_chu_xu_ly,
        } for row in rows])
