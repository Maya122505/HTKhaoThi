from django.db.models import Count, Q
from ..services.scheduling import semester_code
from ..services.faculty_scope import faculty_scope, faculty_id_expression
from ..services.appeal_source import appeal_faculty_scope
from django.utils import timezone
from django.shortcuts import render, redirect
from django.http import JsonResponse, HttpResponse, FileResponse
from django.views.decorators.http import require_GET
from ..services.handover_files import can_read_receipt, open_receipt_file, receipt_attachment
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from khaothi_app.models import (
    HocPhan, PhienBanCotDiem, CauHinhPhucKhao, User, GiangVien, NhanVien, Khoa,
    LopHanhChinh, SinhVien, KyThi, CaThi, LopHocPhan, LopHocPhanSinhVien,
    PhongThi, LichThi, DanhSachThiSinh, PhanCongCoiThi, BienBanViPham,
    DeThi, NopDeThi, RaSoatDeThi, DotInSao, NhatKyInSao, TuiBaiThi, TuiPhach,
    ChiTietGiaoNhan, PhieuGiaoNhan, DonPhucKhao, CauHinhDiemHocPhan, DiemThanhPhan, AuditLog,
    CauHinhThoiGianDotThi, CauHinhHeThong, QuyetToanThuLao
)
from django.utils.dateparse import parse_datetime, parse_date, parse_time
from django.db import transaction
from datetime import datetime

def ensure_actor_logged_in(request, username=None):
    """Compatibility helper: require a real authenticated user.

    The previous implementation silently logged in a demo account, which made
    every portal usable without authentication.  The optional username is kept
    only for callers that still pass it; it is never used to switch identity.
    """
    from django.core.exceptions import PermissionDenied
    if not request.user.is_authenticated:
        raise PermissionDenied('Authentication is required.')
    if username and request.user.role != username:
        raise PermissionDenied('Bạn không có quyền truy cập cổng này.')
    return request.user


def apply_native_score(operation, *args, **kwargs):
    from django.db import DatabaseError, transaction
    from google.api_core.exceptions import GoogleAPICallError, RetryError
    from rest_framework.exceptions import APIException
    from ..services.firebase_client import FirebaseConfigurationError
    from ..services.firestore_attendance import AttendanceConflict, project
    try:
        event = operation(*args, **kwargs)
        project(event)
        return event
    except AttendanceConflict as exc:
        transaction.set_rollback(True)
        error = APIException({'error': str(exc)})
        error.status_code = 409
        raise error from exc
    except (DatabaseError, FirebaseConfigurationError, GoogleAPICallError, RetryError, ValueError) as exc:
        transaction.set_rollback(True)
        error = APIException({'error': 'Chưa xác nhận được hồ sơ trên Firestore. Vui lòng tải lại.'})
        error.status_code = 503
        raise error from exc


def apply_native_plan(kind, actor, *, tracked, execute, extra_checks=(), allow_delete=False):
    from django.db import DatabaseError, transaction
    from google.api_core.exceptions import GoogleAPICallError, RetryError
    from rest_framework.exceptions import APIException
    from ..services.firebase_client import FirebaseConfigurationError
    from ..services.firestore_attendance import AttendanceConflict
    from ..services.firestore_planner import execute_native
    try:
        return execute_native(
            kind, actor, tracked=tracked, execute=execute,
            extra_checks=extra_checks, allow_delete=allow_delete,
        )
    except AttendanceConflict as exc:
        transaction.set_rollback(True)
        error = APIException({'error': str(exc)})
        error.status_code = 409
        raise error from exc
    except (DatabaseError, FirebaseConfigurationError, GoogleAPICallError, RetryError) as exc:
        transaction.set_rollback(True)
        error = APIException({'error': 'Chưa xác nhận được hồ sơ trên Firestore. Vui lòng tải lại.'})
        error.status_code = 503
        raise error from exc


class RoleAPIView(APIView):
    """Base API view enforcing authentication and application roles."""
    required_roles = ()
    permission_classes = [IsAuthenticated]

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if not self.required_roles or request.user.role not in self.required_roles:
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied('Bạn không có quyền thực hiện thao tác này.')
        if request.method not in ('GET', 'OPTIONS', 'HEAD'):
            from ..services.firestore_attendance import native_events_enabled
            if native_events_enabled():
                from ..services.firestore_attendance import recover_pending, AttendanceConflict
                from ..services.firebase_client import FirebaseConfigurationError
                from google.api_core.exceptions import GoogleAPICallError, RetryError
                from django.db import DatabaseError
                from rest_framework.exceptions import APIException
                try:
                    recover_pending()
                except (AttendanceConflict, FirebaseConfigurationError, GoogleAPICallError, RetryError, DatabaseError, ValueError):
                    error = APIException('Cần hoàn tất đồng bộ Firestore trước khi xử lý nghiệp vụ tiếp theo.')
                    error.status_code = 503
                    raise error

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        if request.user.is_authenticated and (request.method not in ('GET','OPTIONS','HEAD') or response.status_code >= 400):
            from ..models import AccessEvent
            AccessEvent.objects.create(actor=request.user, role=request.user.role or '',
                endpoint=type(self).__name__, method=request.method, status=response.status_code)
        return response


def index_view(request):
    """
    View cho trang chủ, điều hướng đến các portal khác nhau.
    """
    return render(request, 'khaothi_app/index.html')

def login_view(request):
    """
    View cho trang đăng nhập.
    """
    from django.contrib.auth import authenticate, login
    role = request.POST.get('role') or request.GET.get('role', '')
    allowed = {'tkt', 'tkct', 'ldp', 'dvcm', 'gv', 'cvht', 'tkcoithi'}
    if role and role not in allowed:
        return HttpResponse('Cổng truy cập không tồn tại.', status=404)
    expected_roles = {'tkcoithi': {'tkt'}}
    if request.method == 'POST':
        user = authenticate(request, username=request.POST.get('username', ''), password=request.POST.get('password', ''))
        if user and role in allowed and user.role in expected_roles.get(role, {role}):
            login(request, user)
            AuditLog.objects.create(actor=user, action=f'Đăng nhập cổng {role}')
            return redirect('/' + role + '/')
        return render(request, 'khaothi_app/login.html', {'login_error': True}, status=401)
    return render(request, 'khaothi_app/login.html')

def logout_view(request):
    """
    Đăng xuất người dùng và chuyển hướng về trang đăng nhập.
    """
    from django.contrib.auth import logout
    if request.user.is_authenticated:
        AuditLog.objects.create(actor=request.user, action='Đăng xuất')
    logout(request)
    return redirect('login')

@require_GET
def handover_file(request):
    if not request.user.is_authenticated:
        return JsonResponse({'error': 'Vui lòng đăng nhập lại.'}, status=401)
    receipt = PhieuGiaoNhan.objects.filter(pk=request.GET.get('id')).first()
    if not receipt or not can_read_receipt(request.user, receipt):
        return JsonResponse({'error': 'Không tìm thấy phiếu hoặc không có quyền truy cập.'}, status=404)
    try:
        stream = open_receipt_file(receipt)
    except FileNotFoundError:
        return JsonResponse({'error': 'Không tìm thấy tệp biên bản.'}, status=404)
    except OSError:
        return JsonResponse({'error': 'Không đọc được tệp biên bản.'}, status=503)
    response = FileResponse(stream, as_attachment=True, filename=receipt_attachment(receipt)['name'],
                            content_type='application/octet-stream')
    response['Cache-Control'] = 'private, no-store'
    return response


def export_pdf_view(request):
    """
    Tạo và trả về một file PDF cho một phiếu bàn giao cụ thể.
    """
    if not request.user.is_authenticated:
        return redirect(f"/login/?next={request.path}")
    p_id = request.GET.get('id')
    if not p_id:
        return HttpResponse("Thiếu mã phiếu bàn giao", status=400)
        
    pgn = PhieuGiaoNhan.objects.select_related('nguoi_giao', 'nguoi_nhan').prefetch_related('chi_tiet__lich_thi', 'chi_tiet__tui_phach').filter(ma_phieu=p_id).first()
    if not pgn:
        return HttpResponse("Không tìm thấy phiếu bàn giao", status=404)
    if not can_read_receipt(request.user, pgn):
        return HttpResponse('Bạn không có quyền xem phiếu giao nhận này.', status=403)
        
    chi_tiets = pgn.chi_tiet.all()
    rooms = [ct.lich_thi for ct in chi_tiets if ct.lich_thi]
    bags = [ct.tui_phach for ct in chi_tiets if ct.tui_phach]
    
    actor_names = {
        "tkt": "Tổ Khảo thí (VNUK)",
        "tkct": "Thư ký Chấm thi",
        "ldp": "Trưởng phòng Khảo thí",
        "dvcm": "Đơn vị Chuyên môn / Giáo vụ Khoa",
        "gv": "Giảng viên / CB Chấm thi",
        "tkcoithi": "Thư ký Ban Coi thi",
        "cvht": "Chuyên viên Hệ thống"
    }
    
    sender_name = actor_names.get(pgn.nguoi_giao.role, pgn.nguoi_giao.username)
    recipient_name = actor_names.get(pgn.nguoi_nhan.role, pgn.nguoi_nhan.username)
    
    context = {
        "phieu": pgn,
        "sender_name": sender_name,
        "recipient_name": recipient_name,
        "rooms": rooms,
        "bags": bags,
        "appeals": [ct.don_phuc_khao_id for ct in chi_tiets if ct.don_phuc_khao_id],
    }
    return render(request, 'khaothi_app/export_pdf.html', context)


class ClientErrorAPI(RoleAPIView):
    required_roles = ('tkt', 'tkct', 'dvcm', 'ldp', 'gv', 'cvht')

    def post(self, request):
        data = request.data
        if not isinstance(data, dict) or any(
            type(data.get(key)) is not int or not 0 <= data[key] <= 10**8
            for key in ('line', 'col')
        ):
            return Response({'error': 'Vị trí lỗi không hợp lệ.'}, status=400)
        # Do not persist browser messages, URLs or stack traces with private data.
        kind = data.get('kind')
        if kind not in ('TypeError', 'ReferenceError', 'SyntaxError', 'RangeError'):
            kind = 'Error'
        AuditLog.objects.create(
            actor=request.user,
            action=f"Lỗi giao diện {request.user.role} · {kind} · dòng {data['line']}, cột {data['col']}",
        )
        return Response({'status': 'logged'})


def _bag_label(t, stage, role, checked):
    if role == 'tkct' and stage == 'MoiTao' and checked:
        return 'Đã đối chiếu hợp lệ'
    return {
        'MoiTao': 'Đã tạo phách', 'DaDuyetBangDiem': 'Đã duyệt bảng điểm',
        'DaDuyet': 'Đã duyệt bảng điểm', 'DaTraVeTKT': 'Đã trả bài',
        'DaDoiChieu': 'Đã đối chiếu hợp lệ', 'KhoaDaPheDuyet': 'Khoa đã phê duyệt',
    }.get(stage, t.get_trang_thai_display())


def _overview_bags(role):
    """No student names, scores or individual codes are needed for dashboard cards."""
    from ..models import MaPhach
    from ..services.services_tkt import score_stage
    counts = MaPhach.objects.values('tui_phach_id').annotate(
        total=Count('pk'),
        restored=Count('thi_sinh__ngay_hoi_phach'),
        checked=Count('pk', filter=Q(trang_thai='DaKiemMa')),
        final=Count('doi_soat__diem_cuoi_cung', filter=Q(doi_soat__trang_thai__in=['DaDoiSoat','DaPhucKhao'])),
        rooms=Count('thi_sinh__lich_thi_id', distinct=True),
    )
    by_bag = {row['tui_phach_id']: row for row in counts}
    rows = []
    for bag in TuiPhach.objects.select_related('hoc_phan').all():
        row = by_bag.get(bag.pk, {})
        n = row.get('total', 0)
        stage = score_stage(bag, n > 0 and row['restored'] == n, all_final=n > 0 and row['final'] == n)
        label = _bag_label(bag, stage, role, n > 0 and row['checked'] == n)
        if role == 'ldp':
            rows.append({'status': label})
        else:
            rows.append({'id': bag.pk, 'subjectName': bag.hoc_phan.ten_hoc_phan if bag.hoc_phan else 'Học phần',
                         'status': label, 'papers': n or bag.so_luong_bai, 'roomCount': row.get('rooms', 0)})
    return rows


def _bag_rows(bags, identities):
    """Fetch only the columns needed by the score and identity projections."""
    from collections import defaultdict, namedtuple
    from ..models import MaPhach

    Result = namedtuple('Result', 'trang_thai diem_cuoi_cung')
    Code = namedtuple('Code', 'pk ma_phach trang_thai thi_sinh_id restored room schedule sbd name doi_soat')
    fields = ['tui_phach_id', 'ma_phach', 'trang_thai', 'thi_sinh_id',
              'thi_sinh__ngay_hoi_phach', 'doi_soat__trang_thai', 'doi_soat__diem_cuoi_cung',
              'thi_sinh__lich_thi_id']
    if identities:
        fields.extend(['thi_sinh__lich_thi__phong_thi__ten_phong', 'thi_sinh__sbd', 'thi_sinh__sinh_vien__ho_ten'])
    grouped = defaultdict(list)
    rows = MaPhach.objects.filter(tui_phach__in=bags).values_list(*fields)
    for bag, code, state, candidate, restored, status_code, grade, schedule, *identity in rows.iterator():
        room, sbd, name = identity or (None, None, None)
        result = Result(status_code, grade) if status_code is not None else None
        grouped[bag].append(Code(code, code, state, candidate, restored, room, schedule, sbd, name, result))
    return grouped


class GetStateAPI(RoleAPIView):
    """
    API DRF đồng bộ dữ liệu động từ Django ORM CSDL cho Frontend JavaScript.
    Cung cấp đầy đủ các trường thuộc tính để hiển thị giao diện không bị undefined.
    """
    required_roles = ('tkt','tkct','dvcm','ldp','gv','cvht')

    def get(self, request, *args, **kwargs):
        role = request.user.role
        scope = request.query_params.get('scope')
        allowed = {'invigilation': ('tkt',), 'planning': ('tkt',), 'recipients': ('tkt',),
                   'scores': ('tkt',), 'approvals': ('ldp',), 'overview': ('ldp', 'tkct', 'gv')}
        if scope and role not in allowed.get(scope, ()):
            return Response({'error': 'Không có quyền xem dữ liệu này.'}, status=403)
        if scope == 'recipients':
            return Response({'actorUsers': list(User.objects.filter(role='dvcm', is_active=True)
                                                .values('id', 'username', 'full_name', 'role'))})
        monitoring = scope == 'invigilation'
        summary = scope == 'overview'
        skip_schedule = scope in ('scores', 'approvals', 'planning') or summary
        # Use the authoritative scoped projection until Firestore has equivalent access checks.
        lich_queryset = LichThi.objects.select_related('lop_hp__hoc_phan', 'ca_thi', 'phong_thi').all()
        if skip_schedule:
            lich_queryset = lich_queryset.none()
        elif role == 'gv':
            lich_queryset = lich_queryset.filter(phan_cong_coi_thi__can_bo__user=request.user, phan_cong_coi_thi__trang_thai='HieuLuc').distinct()
        elif role in ('tkct', 'tkcoithi'):
            lich_queryset = lich_queryset.filter(giao_nhan_chi_tiet__phieu__loai_phieu='TKT_TO_TKCT', giao_nhan_chi_tiet__phieu__trang_thai='DaHoanTat').distinct()
        elif role not in ('tkt', 'ldp'):
            lich_queryset = lich_queryset.none()
        if scope in ('overview', 'scores', 'approvals', 'invigilation'):
            ky_this, ca_this = [], []
        elif role in ('tkt', 'ldp', 'cvht'):
            ky_this = list(KyThi.objects.values())
            ca_this = list(CaThi.objects.values())
        else:
            ky_this = list(KyThi.objects.filter(pk__in=lich_queryset.values_list('ca_thi__ky_thi_id', flat=True)).values())
            ca_this = list(CaThi.objects.filter(pk__in=lich_queryset.values_list('ca_thi_id', flat=True)).values())
        for exam in ky_this:
            exam['semester_code'] = semester_code(exam['hoc_ky'])
        for shift in ca_this:
            shift['ky_thi'] = shift['ky_thi_id']
        classes = []
        exam_id = request.query_params.get('exam') if scope == 'planning' else None
        if role == 'tkt' and (not scope or exam_id):
            courses = LopHocPhan.objects.all()
            if exam_id:
                selected = next((e for e in ky_this if str(e['ma_ky_thi']) == exam_id), None)
                if selected is None:
                    return Response({'error': 'Không tìm thấy kỳ thi.'}, status=404)
                if selected['trang_thai'] == 'DaKetThuc':
                    return Response({'error': 'Kỳ thi đã kết thúc.'}, status=409)
                courses = courses.filter(nam_hoc=selected['nam_hoc'])
            from ..models import HoSoVangThi
            pending = set(HoSoVangThi.objects.filter(trang_thai='ChapNhan', thi_sinh_thay_the__isnull=True)
                          .values_list('danh_sach_thi_sinh__lich_thi__lop_hp_id', flat=True))
            classes = list(courses.values(
                'ma_lop_hp', 'hoc_phan_id', 'hoc_ky', 'nam_hoc', 'hoc_phan__ten_hoc_phan'
            ).annotate(eligible_count=Count('sinh_vien_lien_ket', filter=Q(sinh_vien_lien_ket__is_eligible=True))))
            if exam_id:
                classes = [c for c in classes if semester_code(c['hoc_ky']) == selected['semester_code']]
            if exam_id and not classes:
                return Response({'classes': []})
            from ..services.eligibility import decisions
            effective = decisions([item['ma_lop_hp'] for item in classes])
            for course in classes:
                if course['ma_lop_hp'] in effective:
                    ids, block = effective[course['ma_lop_hp']]
                    course['eligible_count'] = len(ids)
                    course['eligibility_block'] = block
                course['semester_code'] = semester_code(course['hoc_ky'])
                course['needs_replacement'] = course['ma_lop_hp'] in pending
        if scope == 'planning':
            if exam_id:
                return Response({'classes': classes})
            from django.db.models import F
            return Response({
                'classes': classes, 'kyThiData': ky_this, 'caThiData': ca_this,
                'roomsData': [{'ma_phong': p.pk, 'name': p.ten_phong, 'capacity': p.suc_chua,
                               'status': p.trang_thai} for p in PhongThi.objects.order_by('ma_phong')],
                'canBoCoiThiData': list(PhanCongCoiThi.objects.filter(trang_thai='HieuLuc').values(
                    'lich_thi_id', 'vai_tro', ho_ten=F('can_bo__ho_ten'))),
            })
        from ..services.scheduling import not_started
        lich_this = []
        for l in lich_queryset:
            hp = l.lop_hp.hoc_phan if (l.lop_hp and l.lop_hp.hoc_phan) else None
            hp_code = hp.ma_hoc_phan if hp else ''
            hp_name = hp.ten_hoc_phan if hp else 'Học phần'
            lich_this.append({
                'id': l.ma_lich_thi,
                'code': l.ma_lich_thi,
                'lop_hp_id': l.lop_hp_id, 'ngay_thi': l.ngay_thi,
                'can_receive_replacement': l.trang_thai_bai_thi == 'ChuaNhanBai'
                    and l.phong_thi.trang_thai == 'KhaDung' and l.so_luong_sv < l.phong_thi.suc_chua
                    and not_started(l.ngay_thi, l.ca_thi),
                'mon': hp_name,
                'ten_mon': hp_name,
                'ma_hp': hp_code,
                'kyThiId': l.ky_thi_id, 'subjectId': hp_code,
                'subjectName': hp_name,
                'ca': l.ca_thi.ten_ca if l.ca_thi else '',
                'phong': l.phong_thi.ten_phong if l.phong_thi else '',
                'sl': l.so_luong_sv,
                'papers': l.so_luong_sv,
                'trang_thai': l.trang_thai_bai_thi,
                'status': l.trang_thai_bai_thi,
            })
            
        phong_this = []
        lich_thi_da_giao = lich_queryset.select_related(
            'lop_hp__hoc_phan__khoa', 'lop_hp__hoc_phan__bo_mon__khoa', 'tui_bai_thi'
        )
        for l in lich_thi_da_giao:
            count = l.tui_bai_thi.so_luong_bai if hasattr(l, 'tui_bai_thi') else l.so_luong_sv
            hp = l.lop_hp.hoc_phan if (l.lop_hp and l.lop_hp.hoc_phan) else None
            hp_code = hp.ma_hoc_phan if hp else ''
            hp_name = hp.ten_hoc_phan if hp else 'Học phần'
            khoa_name = hp.effective_khoa.ten_khoa if (hp and hp.effective_khoa) else ''
            phong_name = l.phong_thi.ten_phong if l.phong_thi else l.ma_lich_thi
            phong_this.append({
                'id': l.ma_lich_thi,
                'ma_lich_thi': l.ma_lich_thi,
                'ma_phong': l.phong_thi.ma_phong if l.phong_thi else l.ma_lich_thi,
                'name': phong_name,
                'phong': phong_name,
                'kyThiId': l.ky_thi_id, 'subjectId': hp_code,
                'subjectName': hp_name,
                'mon': hp_name,
                'ten_mon': hp_name,
                'ma_hp': hp_code,
                'registered': l.so_luong_sv,
                'lop_hp_id': l.lop_hp_id,
                'ngay_thi': l.ngay_thi,
                'ca': l.ca_thi.ten_ca if l.ca_thi else '',
                'papers': count,
                'sl': count,
                'so_bai': count,
                'status': {
                    'ChuaNhanBai': 'Chờ điểm danh và chốt ca',
                    'ChoNhanTKT': 'Đã chốt ca, chờ TKT nhận bài',
                    'DaBanGiao': 'Đã bàn giao - chờ chốt ca',
                    'DaNhanBai': 'Đã nhận bài tại TKT',
                    'DaChotCa': 'Chưa làm phách' if role == 'tkct' and count else 'Đã chốt ca coi thi',
                    'DaLamPhach': 'Đã làm phách',
                    'DaTraVe': 'Đã trả về từ Thư ký',
                }.get(l.trang_thai_bai_thi, l.trang_thai_bai_thi),
                'trang_thai': l.trang_thai_bai_thi,
                'khoa': khoa_name,
            })
            
        can_bo_coi_thi = []
        assignment_qs = PhanCongCoiThi.objects.select_related(
            'can_bo__khoa', 'can_bo__bo_mon__khoa', 'lich_thi__ca_thi', 'lich_thi__phong_thi', 'lich_thi__lop_hp__hoc_phan'
        ).filter(trang_thai='HieuLuc')
        if skip_schedule or role not in ('tkt', 'ldp'):
            assignment_qs = assignment_qs.none()
        for pc in assignment_qs:
            can_bo_coi_thi.append({
                'lich_thi_id': pc.lich_thi_id,
                'id': pc.can_bo.ma_giang_vien,
                'name': pc.can_bo.ho_ten,
                'ho_ten': pc.can_bo.ho_ten,
                'khoa': pc.can_bo.effective_khoa.ten_khoa if pc.can_bo.effective_khoa else '',
                'vai_tro': pc.vai_tro,
                'actual_hours': float(pc.actual_hours),
                'is_confirmed': pc.is_confirmed,
                'history': [{
                    'id': pc.pk,
                    'date': str(pc.lich_thi.ngay_thi),
                    'shift': pc.lich_thi.ca_thi.ten_ca if pc.lich_thi.ca_thi else '',
                    'room': pc.lich_thi.phong_thi.ten_phong if pc.lich_thi.phong_thi else '',
                    'subject': pc.lich_thi.lop_hp.hoc_phan.ten_hoc_phan if pc.lich_thi.lop_hp else '',
                }],
            })
        if request.user.role == 'gv':
            my_gv = GiangVien.objects.filter(user=request.user).first()
            assignments = PhanCongCoiThi.objects.filter(can_bo=my_gv, trang_thai='HieuLuc').select_related(
                'lich_thi__ca_thi', 'lich_thi__phong_thi', 'lich_thi__lop_hp__hoc_phan'
            ) if my_gv else PhanCongCoiThi.objects.none()
            history = [{
                'id': pc.pk,
                'date': str(pc.lich_thi.ngay_thi),
                'shift': pc.lich_thi.ca_thi.ten_ca if pc.lich_thi.ca_thi else '',
                'room': pc.lich_thi.phong_thi.ten_phong if pc.lich_thi.phong_thi else '',
                'subject': pc.lich_thi.lop_hp.hoc_phan.ten_hoc_phan if pc.lich_thi.lop_hp else '',
                'hours': float(pc.actual_hours),
                'role': pc.vai_tro,
                'confirmed': pc.is_confirmed,
            } for pc in assignments]
            can_bo_coi_thi = [{'code': my_gv.ma_giang_vien, 'history': history}] if my_gv else []
            if summary:
                return Response({'currentGvCode': my_gv.ma_giang_vien if my_gv else '',
                                 'canBoCoiThiData': can_bo_coi_thi})

        if monitoring:
            return Response({
                'lichThiData': lich_this,
                'phongThiGocData': phong_this,
                'canBoCoiThiData': can_bo_coi_thi,
            })

        tui_phachs = _overview_bags(role) if summary else []
        from khaothi_app.models import PhanCongChamThi
        bags = TuiPhach.objects.select_related('hoc_phan', 'nguoi_duyet_khoa', 'nguoi_duyet_diem').prefetch_related(
            'phan_cong_cham__giang_vien'
        )
        if summary:
            bags = bags.none()
        elif request.user.role == 'gv':
            bags = bags.filter(phan_cong_cham__giang_vien__user=request.user).distinct()
        elif request.user.role == 'dvcm':
            bags = bags.filter(faculty_scope('hoc_phan__', 'nhan_vien__user', request.user))
        elif role not in ('tkt', 'tkct', 'ldp'):
            bags = bags.none()
        identities = role in ('tkt', 'tkct') and not scope
        grouped_codes = _bag_rows(bags, identities)
        if role in ('gv', 'dvcm'):
            from django.db.models import Prefetch
            bags = bags.prefetch_related(Prefetch(
                'giao_nhan_chi_tiet', queryset=ChiTietGiaoNhan.objects.select_related('phieu')
            ))
        own_scores = {}
        if role == 'gv':
            from ..models import DiemThi
            own_scores = dict(DiemThi.objects.filter(
                can_bo__user=request.user, ma_phach__tui_phach__in=bags
            ).values_list('ma_phach_id', 'diem'))
        from ..services.services_tkt import score_stage, reconciliation_problem, grader_handover_options
        outgoing = {'dvcm': 'DVCM_TO_TKT', 'tkct': 'TKCT_TO_TKT'}.get(role)
        transferred = set(ChiTietGiaoNhan.objects.filter(
            phieu__loai_phieu=outgoing).exclude(phieu__trang_thai='DaHuy')
            .values_list('tui_phach_id', flat=True)) if outgoing and not summary else set()
        for t in bags:
            hp = t.hoc_phan
            hp_code = hp.ma_hoc_phan if hp else ''
            hp_name = hp.ten_hoc_phan if hp else 'Học phần'
            
            phach_list = []
            phach_student_map = {}
            rooms_set = set()
            
            ma_phachs = sorted(grouped_codes[t.pk], key=lambda m: m.thi_sinh_id or 0)
            phach_list = [m.pk for m in ma_phachs]
            if identities:
                for m in ma_phachs:
                    if m.thi_sinh_id:
                        if m.room is not None:
                            rooms_set.add(m.room)
                        phach_student_map[m.pk] = {'sbd': m.sbd or '—', 'name': m.name or 'Sinh viên'}
            rooms = sorted(rooms_set)
            if role == 'tkct':
                rooms = sorted({m.schedule for m in ma_phachs if m.thi_sinh_id})
            so_bai = len(phach_list) if phach_list else t.so_luong_bai
            restored = bool(ma_phachs) and all(m.thi_sinh_id and m.restored for m in ma_phachs)
            stage = score_stage(t, restored, codes=ma_phachs)
            problem = ''
            if role in ('tkt', 'dvcm', 'ldp') and stage in ('DaDoiChieu','KhoaDaPheDuyet','DaDuyetBangDiem'):
                problem = reconciliation_problem(t, ma_phachs)
                if role == 'tkt' and not problem and not restored:
                    if any(not m.thi_sinh_id for m in ma_phachs):
                        problem = 'Thiếu liên kết mã phách với thí sinh.'
                    elif any(m.restored for m in ma_phachs):
                        problem = 'Đã hồi phách một phần. Cần kiểm tra hồ sơ gốc.'
            status_ui = _bag_label(t, stage, role, bool(ma_phachs) and all(m.trang_thai == 'DaKiemMa' for m in ma_phachs))
            # Lấy grader thực tế từ PhanCongChamThi
            phan_congs = [a for a in t.phan_cong_cham.all() if a.loai_phan_cong == 'ChamChinh']
            custody = grader_handover_options(t, request.user, scores=own_scores) if role in ('gv', 'dvcm') else {}
            grader1_str = ''
            grader2_str = ''
            for assignment in phan_congs:
                if assignment.vai_tro == 'Cán bộ chấm thi 1':
                    grader1_str = assignment.giang_vien.ma_giang_vien
                elif assignment.vai_tro == 'Cán bộ chấm thi 2':
                    grader2_str = assignment.giang_vien.ma_giang_vien

            tui_phachs.append({
                'id': t.ma_tui,
                'ma_tui': t.ma_tui, 'kyThiId': t.ky_thi_id,
                'subjectId': hp_code,
                'subjectName': hp_name,
                'mon': hp_name,
                'ten_mon': hp_name,
                'papers': so_bai,
                'so_bai': so_bai,
                'rooms': rooms,
                'phachGoc': phach_list,
                'ownScores': {code: own_scores[code] for code in phach_list if code in own_scores},
                'finalScores': {
                    m.ma_phach: m.doi_soat.diem_cuoi_cung
                    for m in ma_phachs if m.doi_soat is not None
                } if role in ('dvcm', 'ldp') else {},
                'phachStudentMap': phach_student_map,
                'status': status_ui,
                'scoreStage': stage,
                'scoreProblem': problem,
                'reviewCodes': [m.pk for m in ma_phachs if getattr(getattr(m, 'doi_soat', None), 'trang_thai', '') == 'YeuCauRaSoat']
                    if role in ('gv', 'tkt') and stage == 'ChoKhopDiem' else [],
                'mismatchCount': sum(getattr(getattr(m, 'doi_soat', None), 'trang_thai', '') == 'Lech' for m in ma_phachs)
                    if role == 'tkt' and stage == 'ChoKhopDiem' else 0,
                'restored': restored,
                'ngay_cong_bo_diem': t.ngay_cong_bo_diem,
                **custody,
                'facultyId': hp.effective_khoa_id if hp else None,
                'canReturn': t.pk not in transferred and not custody.get('awaitingGraderReturn') and (
                    (role == 'tkct' and stage == 'DaKhoa' and not phan_congs) or
                    (role == 'dvcm' and stage in ('DaDoiChieu', 'KhoaDaPheDuyet', 'DaDuyetBangDiem'))
                ),
                'trang_thai': t.trang_thai,
                'grader1': grader1_str,
                'grader2': grader2_str,
                # Audit fields mới
                'nguoi_duyet_khoa': t.nguoi_duyet_khoa.full_name if t.nguoi_duyet_khoa else None,
                'ngay_duyet_khoa': str(t.ngay_duyet_khoa) if t.ngay_duyet_khoa else None,
                'nguoi_duyet_diem': t.nguoi_duyet_diem.full_name if t.nguoi_duyet_diem else None,
                'ngay_duyet_diem': str(t.ngay_duyet_diem) if t.ngay_duyet_diem else None,
                'created_at': str(t.created_at) if t.created_at else None,
            })
            
        if scope == 'scores':
            fields = ('id', 'subjectName', 'papers', 'scoreStage', 'status', 'restored',
                      'scoreProblem', 'reviewCodes', 'mismatchCount', 'ngay_cong_bo_diem')
            return Response({'tuiPhachData': [{k: t[k] for k in fields} for t in tui_phachs]})
        if summary and role == 'tkct':
            slips = PhieuGiaoNhan.objects.filter(
                Q(nguoi_nhan=request.user, trang_thai='ChoXacNhan') |
                Q(nguoi_giao=request.user, trang_thai='DaHuy'))
            return Response({
                'tuiPhachData': tui_phachs,
                'pendingRooms': LichThi.objects.filter(
                    trang_thai_bai_thi='DaChotCa', giao_nhan_chi_tiet__phieu__loai_phieu='TKT_TO_TKCT',
                    giao_nhan_chi_tiet__phieu__trang_thai='DaHoanTat'
                ).filter(Q(tui_bai_thi__so_luong_bai__gt=0) |
                         Q(tui_bai_thi__isnull=True, so_luong_sv__gt=0)).distinct().count(),
                'phieuGiaoNhanData': [
                    {'id': p.pk, 'canRespond': p.trang_thai == 'ChoXacNhan',
                     'sender': 'tkct' if p.nguoi_giao_id == request.user.pk else '',
                     'status': 'Bị từ chối' if p.trang_thai == 'DaHuy' else 'Chờ bạn xác nhận',
                     'rejectReason': p.log_xac_nhan if p.trang_thai == 'DaHuy' else ''}
                    for p in slips],
            })
        phieu_giao_nhan = []
        phieus = PhieuGiaoNhan.objects.select_related('nguoi_giao', 'nguoi_nhan').prefetch_related(
            'chi_tiet__lich_thi__tui_bai_thi', 'chi_tiet__lich_thi__lop_hp__hoc_phan'
        )
        if role == 'cvht' or skip_schedule:
            phieus = phieus.none()
        elif role not in ('tkt', 'ldp'):
            phieus = phieus.filter(Q(nguoi_giao=request.user) | Q(nguoi_nhan=request.user))
        for p in phieus:
            sender_role = p.nguoi_giao.role if (p.nguoi_giao and hasattr(p.nguoi_giao, 'role') and p.nguoi_giao.role) else (p.nguoi_giao.username if p.nguoi_giao else '')
            receiver_role = p.nguoi_nhan.role if (p.nguoi_nhan and hasattr(p.nguoi_nhan, 'role') and p.nguoi_nhan.role) else (p.nguoi_nhan.username if p.nguoi_nhan else '')
            phieu_giao_nhan.append({
                'id': p.ma_phieu,
                'ma_phieu': p.ma_phieu,
                'attachment': receipt_attachment(p),
                'canRespond': p.nguoi_nhan_id == request.user.pk and p.trang_thai == 'ChoXacNhan',
                'sender': sender_role,
                'sender_name': p.nguoi_giao.full_name if p.nguoi_giao else 'Bên giao',
                'receiver': receiver_role,
                'recipient': receiver_role,
                'receiver_name': p.nguoi_nhan.full_name if p.nguoi_nhan else 'Bên nhận',
                'recipient_name': p.nguoi_nhan.full_name if p.nguoi_nhan else 'Bên nhận',
                'flow': f"{p.nguoi_giao.full_name if p.nguoi_giao else 'Bên giao'} ➔ {p.nguoi_nhan.full_name if p.nguoi_nhan else 'Bên nhận'}",
                'qty': p.chi_tiet.count(),
                'status': {'ChoXacNhan': 'Chờ bạn xác nhận' if p.nguoi_nhan_id == request.user.pk else 'Chờ bên nhận xác nhận', 'DaHoanTat': 'Đã hoàn tất', 'DaHuy': 'Bị từ chối', 'DaXacNhan': 'Đã xác nhận'}.get(p.trang_thai, p.trang_thai),
                'trang_thai': p.trang_thai,
                'date': str(p.ngay_giao),
                'rejectReason': p.log_xac_nhan if p.trang_thai == 'DaHuy' else '',
                'type': p.get_loai_phieu_display(), 'loai_phieu': p.loai_phieu,
                'roomDetails': [{
                    'id': ct.lich_thi_id,
                    'subjectName': ct.lich_thi.lop_hp.hoc_phan.ten_hoc_phan
                    if ct.lich_thi.lop_hp_id and ct.lich_thi.lop_hp.hoc_phan_id else '',
                    'papers': getattr(getattr(ct.lich_thi, 'tui_bai_thi', None), 'so_luong_bai', None),
                } for ct in p.chi_tiet.all() if ct.lich_thi_id],
                'rooms': [ct.lich_thi_id for ct in p.chi_tiet.all() if ct.lich_thi_id],
                'bags': [ct.tui_phach_id for ct in p.chi_tiet.all() if ct.tui_phach_id],
                'appeals': [ct.don_phuc_khao_id for ct in p.chi_tiet.all() if ct.don_phuc_khao_id],
            })
            
        phuc_khao = []
        appeals = DonPhucKhao.objects.select_related(
            'sinh_vien', 'hoc_phan', 'lich_thi__lop_hp__hoc_phan',
            'ma_phach__thi_sinh__sinh_vien', 'ma_phach__thi_sinh__lich_thi__lop_hp__hoc_phan',
            'ma_phach__tui_phach__hoc_phan', 'nguoi_cong_bo')
        returned_ids = set(ChiTietGiaoNhan.objects.filter(
            phieu__loai_phieu='DVCM_TO_TKT_PHUC_KHAO', phieu__trang_thai='DaHoanTat'
        ).values_list('don_phuc_khao_id', flat=True)) if role in ('tkt','ldp') else set()
        if request.user.role not in ('tkt', 'ldp'):
            appeals = appeals.none()
        from ..models import BangDiemHocPhan
        appeal_rows = list(appeals)
        approved_totals = set()
        if role == 'ldp' and not summary:
            course_ids = {a.effective_lich_thi.lop_hp_id for a in appeal_rows
                          if a.effective_lich_thi and a.effective_lich_thi.lop_hp_id}
            student_ids = {a.effective_sinh_vien_id for a in appeal_rows if a.effective_sinh_vien_id}
            approved_totals = set(BangDiemHocPhan.objects.filter(
                trang_thai='DaDuyet', lop_hp_id__in=course_ids, sinh_vien_id__in=student_ids
            ).values_list('lop_hp_id', 'sinh_vien_id'))
        for pk in appeal_rows:
            if summary:
                phuc_khao.append({'status': pk.trang_thai,
                                   'readyForApproval': not pk.requires_custody or pk.pk in returned_ids})
                continue
            exam = pk.effective_lich_thi
            student = pk.effective_sinh_vien
            course = pk.effective_hoc_phan
            phuc_khao.append({
                'checkApprovedTotal': bool(exam and exam.lop_hp_id and pk.diem_phuc_khao_cuoi is not None
                    and pk.diem_phuc_khao_cuoi != pk.diem_goc
                    and (exam.lop_hp_id, pk.effective_sinh_vien_id) in approved_totals),
                'id': pk.ma_don,
                'ma_don': pk.ma_don,
                'msv': pk.effective_sinh_vien_id, 'originalPt1': pk.diem_goc, 'ptFinal': pk.diem_phuc_khao_cuoi,
                'readyForApproval': not pk.requires_custody or pk.pk in returned_ids,
                'studentName': student.ho_ten if student else '',
                'sinh_vien': student.ho_ten if student else '',
                'subjectName': course.ten_hoc_phan if course else '',
                'mon': course.ten_hoc_phan if course else '',
                'status': pk.trang_thai,
                'ngay_cong_bo': pk.ngay_cong_bo.isoformat() if pk.ngay_cong_bo else None,
                'nguoi_cong_bo': (pk.nguoi_cong_bo.full_name or pk.nguoi_cong_bo.username) if pk.nguoi_cong_bo else None,
            })

        if role == 'dvcm':
            from ..services.services_tkt import returnable_appeals
            faculty = NhanVien.objects.filter(user=request.user).values_list('khoa_id', flat=True).first()
            lecturers = GiangVien.objects.filter(faculty_scope(value=faculty), user__is_active=True, user__role='gv') if faculty else GiangVien.objects.none()
            can_bo_coi_thi = [{'id': g.pk, 'name': g.ho_ten, 'user_id': g.user_id} for g in lecturers]
            codes = {g.user_id: g.pk for g in lecturers}
            eligible = set(returnable_appeals(request.user).values_list('pk', flat=True))
            appeals = DonPhucKhao.objects.filter(appeal_faculty_scope(request.user)).select_related(
                'hoc_phan', 'lich_thi__lop_hp__hoc_phan',
                'ma_phach__thi_sinh__lich_thi__lop_hp__hoc_phan', 'ma_phach__tui_phach__hoc_phan').distinct()
            sent = set(ChiTietGiaoNhan.objects.filter(phieu__loai_phieu='TKT_TO_DVCM_PHUC_KHAO')
                       .exclude(phieu__trang_thai='DaHuy').values_list('don_phuc_khao_id', flat=True))
            original_graders = {}
            for case_id, grader_id in PhanCongChamThi.objects.filter(
                    loai_phan_cong='ChamChinh', tui_phach__danh_sach_phach__don_phuc_khao__in=appeals
            ).values_list('tui_phach__danh_sach_phach__don_phuc_khao__pk', 'giang_vien_id'):
                original_graders.setdefault(case_id, []).append(grader_id)
            phuc_khao = [{
                'originalGraders': original_graders.get(pk.pk, []),
                'canAssign': not pk.requires_custody or bool(pk.ngay_rut_bai and pk.pk not in sent),
                'id': pk.pk, 'subjectName': pk.effective_hoc_phan.ten_hoc_phan if pk.effective_hoc_phan else '', 'status': pk.trang_thai,
                'graderPk': codes.get(pk.nguoi_cham_phuc_khao_id), 'canReturn': pk.pk in eligible,
            } for pk in appeals]

        if scope in ('overview', 'approvals'):
            settlement_fields = ('ngay_duyet',) if summary else (
                'ma_quyet_toan', 'ky_thi__ten_ky_thi', 'tong_so_ca', 'tong_so_gio', 'tong_tien', 'ngay_duyet')
            return Response({
                'tuiPhachData': tui_phachs, 'phucKhaoData': phuc_khao,
                'settlements': list(QuyetToanThuLao.objects.order_by('-created_at').values(*settlement_fields)),
            })
        hoc_phans = list(HocPhan.objects.annotate(effective_khoa_id_sql=faculty_id_expression()).values(
            'ma_hoc_phan', 'ma_hp', 'ten_hoc_phan', 'so_tin_chi', 'effective_khoa_id_sql', 'bo_mon_id'))
        for hp_data in hoc_phans:
            hp_data['khoa_id'] = hp_data.pop('effective_khoa_id_sql')

        system_configs = {'nhapDiem': {}, 'phucKhao': {}}
        for ch in CauHinhThoiGianDotThi.objects.all():
            key = f"{ch.nam_hoc}_{ch.hoc_ky}_{ch.dot_thi}"
            # Lấy toàn bộ cấu hình mới
            system_configs['nhapDiem'][key] = {
                'start': timezone.localtime(ch.tg_bat_dau_nhap).strftime('%Y-%m-%dT%H:%M') if ch.tg_bat_dau_nhap else '',
                'end': timezone.localtime(ch.tg_khoa_cong_nhap).strftime('%Y-%m-%dT%H:%M') if ch.tg_khoa_cong_nhap else '',
                'publish': timezone.localtime(ch.tg_cong_bo_diem).strftime('%Y-%m-%dT%H:%M') if ch.tg_cong_bo_diem else '',
                'nop_de': timezone.localtime(ch.tg_nop_de_thi).strftime('%Y-%m-%dT%H:%M') if ch.tg_nop_de_thi else '',
                'nhap_tp': timezone.localtime(ch.tg_nhap_diem_tp).strftime('%Y-%m-%dT%H:%M') if ch.tg_nhap_diem_tp else '',
                'trong_so': timezone.localtime(ch.tg_cau_hinh_trong_so).strftime('%Y-%m-%dT%H:%M') if ch.tg_cau_hinh_trong_so else '',
                'dieu_kien': timezone.localtime(ch.tg_chot_dieu_kien_thi).strftime('%Y-%m-%dT%H:%M') if ch.tg_chot_dieu_kien_thi else '',
                'quy_doi': timezone.localtime(ch.tg_chot_quy_doi).strftime('%Y-%m-%dT%H:%M') if ch.tg_chot_quy_doi else '',
            }
            system_configs['phucKhao'][key] = {
                'start': timezone.localtime(ch.tg_mo_nhan_don_pk).strftime('%Y-%m-%dT%H:%M') if ch.tg_mo_nhan_don_pk else '',
                'end': timezone.localtime(ch.tg_khoa_nhan_don_pk).strftime('%Y-%m-%dT%H:%M') if ch.tg_khoa_nhan_don_pk else '',
                'deadline': timezone.localtime(ch.han_chot_cham_pk).strftime('%Y-%m-%dT%H:%M') if ch.han_chot_cham_pk else '',
            }
        
        system_globals = {}
        for config in CauHinhHeThong.objects.all():
            system_globals[config.key] = config.value
        if role != 'cvht':
            system_configs = {'nhapDiem': {}, 'phucKhao': {}}
            system_globals = {}

        logs = []
        audit_entries = AuditLog.objects.select_related('actor').order_by('-timestamp') if request.user.role == 'cvht' else AuditLog.objects.none()
        for log in audit_entries[:50]:
            logs.append({
                'id': log.id,
                'timestamp': timezone.localtime(log.timestamp).strftime('%Y-%m-%d %H:%M:%S'),
                'actor': log.actor.username,
                'actor_name': log.actor.full_name or log.actor.username,
                'action': log.action,
                'ip': log.ip_address
            })

        data = {
            'classes': classes,
            'subjectsData': [{'code': hp['ma_hoc_phan'], 'name': hp['ten_hoc_phan']} for hp in hoc_phans] if role == 'cvht' else [],
            'roomsData': [{'ma_phong': p.pk, 'name': p.ten_phong, 'capacity': p.suc_chua, 'status': p.trang_thai}
                          for p in PhongThi.objects.order_by('ma_phong')] if role in ('cvht', 'tkt') else [],
            'kyThiData': ky_this,
            'caThiData': ca_this,
            'lichThiData': lich_this,
            'hocPhiData': hoc_phans,
            'lopThiDiemData': [],
            'phongThiGocData': phong_this,
            'tuiPhachData': tui_phachs,
            'phieuGiaoNhanData': phieu_giao_nhan,
            'canBoCoiThiData': can_bo_coi_thi,
            'phucKhaoData': phuc_khao,
            'systemConfigsData': system_configs,
            'systemGlobals': system_globals,
            'settlements': list(QuyetToanThuLao.objects.order_by('-created_at').values(
                'ma_quyet_toan','ky_thi__ten_ky_thi','tong_so_ca','tong_so_gio','tong_tien','ngay_duyet'
            )) if role=='ldp' else [],
            'auditLogs': logs
        }
        # Chỉ trả về định danh tối thiểu để các màn hình tạo phiếu giao nhận
        # chọn đúng User nhận; không dùng mã hiển thị của hồ sơ nghiệp vụ thay
        # cho khóa User.
        actor_users = User.objects.filter(
            role__in=('tkt', 'tkct', 'dvcm', 'gv', 'ldp', 'cvht'), is_active=True,
        )
        if role == 'tkt':
            actor_users = actor_users.filter(role__in=('tkct', 'dvcm'))
        elif role == 'tkct':
            actor_users = actor_users.filter(role='tkt')
        elif role == 'gv':
            actor_users = actor_users.filter(
                Q(role='tkt') | Q(role='dvcm', nhan_vien_profile__khoa_id__in=bags.annotate(
                    bag_faculty_id=faculty_id_expression('hoc_phan__')).values('bag_faculty_id'))
            )
        elif role == 'dvcm':
            faculty_id = NhanVien.objects.filter(user=request.user).values_list('khoa_id', flat=True).first()
            if faculty_id:
                actor_users = actor_users.filter(
                    Q(role='tkt') | (Q(role='gv') & faculty_scope('giang_vien_profile__', value=faculty_id))
                )
            else:
                actor_users = actor_users.filter(role='tkt')
        elif role != 'ldp':
            actor_users = actor_users.none()
        actor_fields = ['id', 'username', 'full_name', 'role']
        if role == 'gv':
            from django.db.models import F
            actor_users = actor_users.annotate(facultyId=F('nhan_vien_profile__khoa_id'))
            actor_fields.append('facultyId')
        data['actorUsers'] = list(actor_users.values(*actor_fields).distinct())
        if request.user.role == 'gv':
            gv = GiangVien.objects.filter(user=request.user).first()
            data['currentGvCode'] = gv.ma_giang_vien if gv else ''
        return Response(data, status=status.HTTP_200_OK)


from django.utils.decorators import method_decorator

class SaveStateAPI(APIView):
    permission_classes = [IsAuthenticated]
    def post(self, request, *args, **kwargs):
        return Response({'error': 'This endpoint is deprecated. Use the specific APIs.'}, status=status.HTTP_410_GONE)
    permission_classes = [IsAuthenticated]
