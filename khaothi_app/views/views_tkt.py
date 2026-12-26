from functools import wraps
from threading import Lock

from ..services.scheduling import semester_code, overlapping_exams, available_lecturers, busy_invigilators, not_started
from ..services.catalog import eligible_enrollments
from django.shortcuts import render
from django.conf import settings
from django.contrib.auth.decorators import login_required
from rest_framework.views import APIView
from rest_framework.exceptions import APIException, ValidationError
from rest_framework.response import Response
from rest_framework import status
from django.db.models import F, Q, Sum
from django.utils import timezone
from django.urls import reverse
from urllib.parse import urlencode
from pathlib import PurePosixPath
import uuid
from ..models import KyThi, CaThi, HocPhan, PhongThi, User, GiangVien, SinhVien, MaPhach, LichThi, PhieuGiaoNhan, ChiTietGiaoNhan, DonPhucKhao, PhanCongCoiThi, LopHocPhan, DanhSachThiSinh, TuiBaiThi, TuiPhach, DiemThi, AuditLog, DeThi, NopDeThi, RaSoatDeThi, DotInSao, NhatKyInSao, BoMon, NhanVien, PhanCongChamThi
from django.db import transaction, connection, DatabaseError
from ..forms.forms_tkt import KyThiForm, CaThiForm, LapLichThiForm
from ..services.services_tkt import DoiSoatTKTService, GiaoNhanTKTService, PhucKhaoService
from ..services.firestore_repository import FirestoreRepository
from ..serializers import (
    LichThiSerializer, PhieuGiaoNhanSerializer, DonPhucKhaoSerializer, KyThiSerializer,
    CaThiSerializer, PhanCongCoiThiSerializer, TuiPhachSerializer
)
from .views_common import RoleAPIView, ensure_actor_logged_in

# ===================================================================
# 1. Template Rendering Views
# ===================================================================

def tkt_dashboard_view(request):
    from .views_common import ensure_actor_logged_in
    ensure_actor_logged_in(request, 'tkt')
    return render(request, 'khaothi_app/tkt/giaodienTKT.html')

def quan_ly_ky_thi_view(request):
    ensure_actor_logged_in(request, 'tkt')
    return render(request, 'khaothi_app/tkt/giaodienTKT.html', {'initial_view': 'view-ky-thi'})

def lap_lich_thi_view(request):
    ensure_actor_logged_in(request, 'tkt')
    return render(request, 'khaothi_app/tkt/giaodienTKT.html', {'initial_view': 'view-danh-sach-lich'})

def nhap_diem_view(request):
    ensure_actor_logged_in(request, 'tkt')
    return render(request, 'khaothi_app/tkt/giaodienTKT.html', {'initial_view': 'view-nhap-diem'})

def phuc_khao_view(request):
    ensure_actor_logged_in(request, 'tkt')
    return render(request, 'khaothi_app/tkt/giaodienTKT.html', {'initial_view': 'view-phuc-khao'})

def giao_nhan_view(request):
    ensure_actor_logged_in(request, 'tkt')
    return render(request, 'khaothi_app/tkt/giaodienTKT.html', {'initial_view': 'view-nhan-bai'})

def de_thi_view(request):
    from django.core.exceptions import PermissionDenied
    ensure_actor_logged_in(request)
    if request.user.role not in ('gv','dvcm','ldp','tkt'):
        raise PermissionDenied
    return render(request, 'khaothi_app/tkt/de_thi.html', {
        'card': f'khaothi_app/{request.user.role}/partials/_actor_info.html',
        'exams': KyThi.objects.order_by('-ngay_bat_dau', 'pk'),
        'courses': exam_courses(request.user).order_by('ten_hoc_phan'),
    })


def exam_courses(user):
    courses = HocPhan.objects.all()
    if user.role == 'gv':
        return courses.filter(lop_hoc_phan__giang_vien__user=user).distinct()
    if user.role == 'dvcm':
        return courses.filter(khoa__nhan_vien__user=user).distinct()
    return courses

def can_bo_coi_thi_view(request):
    ensure_actor_logged_in(request, 'tkt')
    return render(request, 'khaothi_app/tkt/giaodienTKT.html', {'initial_view': 'view-gio-coi'})

# ===================================================================
# 2. API Endpoints
# ===================================================================

def pending_collections():
    return LichThi.objects.filter(
        trang_thai_bai_thi='ChoNhanTKT', tui_bai_thi__trang_thai='DaThuHoi',
        tui_bai_thi__so_luong_bai__gt=0,
    )


class GiaoNhanDataAPI(RoleAPIView):
    required_roles = ('tkt',)
    def get(self, request, *args, **kwargs):
        user = request.user
        if getattr(settings, 'FIREBASE_READS', False):
            schedules = {r.get('_source_pk'): r for r in FirestoreRepository(LichThi).list()}
            classes = {r.get('_source_pk'): r for r in FirestoreRepository(LopHocPhan).list()}
            courses = {r.get('_source_pk'): r for r in FirestoreRepository(HocPhan).list()}
            shifts = {r.get('_source_pk'): r for r in FirestoreRepository(CaThi).list()}
            rooms = {r.get('_source_pk'): r for r in FirestoreRepository(PhongThi).list()}

            def schedule_item(row, bag=None):
                lop = classes.get(row.get('lop_hp_id'), {})
                course = courses.get(lop.get('hoc_phan_id'), {})
                shift = shifts.get(row.get('ca_thi_id'), {})
                room = rooms.get(row.get('phong_thi_id'), {})
                return {
                    'ma_lich_thi': row.get('_source_pk'),
                    'lop_hp': f"{course.get('ten_hoc_phan')} ({lop.get('_source_pk')})" if lop else None,
                    'ten_hoc_phan': course.get('ten_hoc_phan', ''),
                    'ca_thi': f"{shift.get('ten_ca')} - {shift.get('ngay_thi')}" if shift else None,
                    'phong_thi': room.get('ten_phong'), 'ngay_thi': shift.get('ngay_thi'),
                    'so_luong_sv': row.get('so_luong_sv'),
                    'so_luong_bai': bag.get('so_luong_bai') if bag else None,
                    'trang_thai_bai_thi': row.get('trang_thai_bai_thi'),
                }

            bag_rows = {r.get('_source_pk'): r for r in FirestoreRepository(TuiBaiThi).list()}
            details = FirestoreRepository(ChiTietGiaoNhan).list()
            receipt_rows = FirestoreRepository(PhieuGiaoNhan).list()
            pending_receipts = {
                p.get('_source_pk') for p in receipt_rows
                if p.get('loai_phieu') == 'TKT_TO_TKCT' and p.get('trang_thai') == 'ChoXacNhan'
            }
            pending_schedule_ids = {
                d.get('lich_thi_id') for d in details
                if d.get('phieu_id') in pending_receipts
            }
            handed = []
            waiting = []
            for row in schedules.values():
                bag = next((b for b in bag_rows.values() if b.get('lich_thi_id') == row.get('_source_pk')), None)
                item = schedule_item(row, bag)
                if row.get('trang_thai_bai_thi') == 'DaNhanBai' and row.get('_source_pk') not in pending_schedule_ids:
                    handed.append(item)
                if row.get('trang_thai_bai_thi') == 'ChoNhanTKT' and bag and bag.get('trang_thai') == 'DaThuHoi' and (bag.get('so_luong_bai') or 0) > 0:
                    waiting.append(item)
            users = FirestoreRepository(User).list()
            user_map = {u.get('_source_pk'): u for u in users}
            departments = {r['_source_pk']: r for r in FirestoreRepository(BoMon).list()}
            phach_rows = FirestoreRepository(TuiPhach).list()
            phach_map = {r['_source_pk']: r for r in phach_rows}
            bags_by_schedule = {r['lich_thi_id']: r for r in bag_rows.values()}

            def phach_item(row):
                course = courses.get(row['hoc_phan_id'], {})
                faculty = departments.get(course.get('bo_mon_id'), {}).get('khoa_id') if course.get('bo_mon_id') else course.get('khoa_id')
                return {'ma_tui': row['_source_pk'], 'hoc_phan': f"{course['ten_hoc_phan']} ({course['_source_pk']})" if course else None,
                        'so_luong_bai': row['so_luong_bai'], 'trang_thai': dict(TuiPhach.STATUS_CHOICES).get(row['trang_thai'], row['trang_thai']), 'faculty_id': faculty}

            details_by_receipt = {}
            for detail in details:
                phach = phach_map.get(detail.get('tui_phach_id'))
                schedule = schedules.get(detail.get('lich_thi_id'))
                details_by_receipt.setdefault(detail.get('phieu_id'), []).append({
                    'tui_phach': phach_item(phach) if phach else None,
                    'lich_thi': schedule_item(schedule, bags_by_schedule.get(schedule['_source_pk'])) if schedule else None,
                    'don_phuc_khao': detail.get('don_phuc_khao_id'),
                    'tinh_trang': detail.get('tinh_trang'),
                })
            def receipt_item(row):
                giver = user_map.get(row.get('nguoi_giao_id'), {})
                receiver = user_map.get(row.get('nguoi_nhan_id'), {})
                file_name = row.get('bien_ban_giao_nhan')
                attachment = {'name': PurePosixPath(file_name).name, 'url': reverse('handover_file') + '?' + urlencode({'id': row['_source_pk']})} if file_name else None
                def user_item(account):
                    return {key: account.get(key) for key in ('id', 'username', 'full_name', 'role')}
                return {
                    'ma_phieu': row.get('_source_pk'),
                    'nguoi_giao': user_item(giver), 'nguoi_nhan': user_item(receiver),
                    'ngay_giao': row.get('ngay_giao'), 'loai_phieu': dict(PhieuGiaoNhan.LOAI_PHIEU_CHOICES).get(row.get('loai_phieu'), row.get('loai_phieu')),
                    'attachment': attachment,
                    'bien_ban_giao_nhan': attachment['url'] if attachment else None,
                    'log_xac_nhan': row.get('log_xac_nhan'), 'trang_thai': dict(PhieuGiaoNhan.STATUS_CHOICES).get(row.get('trang_thai'), row.get('trang_thai')),
                    'chi_tiet': details_by_receipt.get(row.get('_source_pk'), []),
                }
            phieu_pending = [receipt_item(row) for row in receipt_rows if row.get('nguoi_nhan_id') == user.pk and row.get('trang_thai') == 'ChoXacNhan']
            phieu_history = [receipt_item(row) for row in sorted(receipt_rows, key=lambda row: row.get('ngay_giao') or '', reverse=True)]
            receipts_by_id = {r['_source_pk']: r for r in receipt_rows}
            returned, transferred = set(), set()
            for detail in details:
                receipt = receipts_by_id.get(detail.get('phieu_id'), {})
                if receipt.get('loai_phieu') == 'TKCT_TO_TKT' and receipt.get('trang_thai') == 'DaHoanTat':
                    returned.add(detail.get('tui_phach_id'))
                if receipt.get('loai_phieu') == 'TKT_TO_DVCM' and receipt.get('trang_thai') in ('ChoXacNhan', 'DaXacNhan', 'DaHoanTat'):
                    transferred.add(detail.get('tui_phach_id'))
            coded = {r.get('tui_phach_id') for r in FirestoreRepository(MaPhach).list()}
            assigned = {r.get('tui_phach_id') for r in FirestoreRepository(PhanCongChamThi).list()}
            available = [r for r in phach_rows if r['_source_pk'] not in transferred | assigned and ((r['trang_thai'] == 'MoiTao' and r['_source_pk'] not in coded) or (r['trang_thai'] == 'DaTraVeTKT' and r['_source_pk'] in returned))]
            faculty_by_user = {r['user_id']: r['khoa_id'] for r in FirestoreRepository(NhanVien).list() if r.get('user_id') and r.get('khoa_id')}
            recipients = [u for u in users if u.get('is_active') and u.get('role') in ('tkct', 'dvcm')]
            return Response({
                'lich_thi_ban_giao': handed,
                'lich_thi_cho_nhan': waiting,
                'tui_phach_ban_giao': [phach_item(row) for row in available],
                'phieu_cho_xac_nhan': phieu_pending,
                'lich_su_phieu': phieu_history,
                'nguoi_nhan_tkct': [dict(id=u.get('_source_pk'), username=u.get('username'), full_name=u.get('full_name')) for u in recipients if u.get('role') == 'tkct'],
                'nguoi_nhan_dvcm': [dict(id=u.get('_source_pk'), username=u.get('username'), full_name=u.get('full_name'), nhan_vien_profile__khoa_id=faculty_by_user[u['_source_pk']]) for u in recipients if u.get('role') == 'dvcm' and u['_source_pk'] in faculty_by_user],
            }, status=status.HTTP_200_OK)
        lich_thi_co_the_ban_giao = LichThi.objects.filter(
            trang_thai_bai_thi='DaNhanBai'
        ).exclude(pk__in=LichThi.objects.filter(
            giao_nhan_chi_tiet__phieu__loai_phieu='TKT_TO_TKCT',
            giao_nhan_chi_tiet__phieu__trang_thai='ChoXacNhan'
        )).select_related('lop_hp__hoc_phan', 'ca_thi', 'phong_thi', 'tui_bai_thi')
        lich_thi_cho_nhan = pending_collections().select_related(
            'lop_hp__hoc_phan', 'ca_thi', 'phong_thi', 'tui_bai_thi'
        )
        from ..services.services_tkt import available_teaching_bags
        tui_phach_co_the_ban_giao = available_teaching_bags().exclude(pk__in=TuiPhach.objects.filter(
            giao_nhan_chi_tiet__phieu__loai_phieu='TKT_TO_DVCM',
            giao_nhan_chi_tiet__phieu__trang_thai='ChoXacNhan'
        )).select_related('hoc_phan')
        phieu_cho_xac_nhan = PhieuGiaoNhan.objects.filter(
            nguoi_nhan=user, trang_thai='ChoXacNhan'
        ).select_related('nguoi_giao', 'nguoi_nhan').prefetch_related('chi_tiet__lich_thi__tui_bai_thi', 'chi_tiet__tui_phach__hoc_phan')
        lich_su_phieu = PhieuGiaoNhan.objects.all().select_related('nguoi_giao', 'nguoi_nhan').prefetch_related('chi_tiet__lich_thi__tui_bai_thi', 'chi_tiet__tui_phach__hoc_phan').order_by('-ngay_giao')

        lich_thi_serializer = LichThiSerializer(lich_thi_co_the_ban_giao, many=True)
        phieu_cho_xac_nhan_serializer = PhieuGiaoNhanSerializer(phieu_cho_xac_nhan, many=True)
        lich_su_phieu_serializer = PhieuGiaoNhanSerializer(lich_su_phieu, many=True)

        data = {
            'lich_thi_ban_giao': lich_thi_serializer.data,
            'lich_thi_cho_nhan': LichThiSerializer(lich_thi_cho_nhan, many=True).data,
            'tui_phach_ban_giao': TuiPhachSerializer(tui_phach_co_the_ban_giao, many=True).data,
            'phieu_cho_xac_nhan': phieu_cho_xac_nhan_serializer.data,
            'lich_su_phieu': lich_su_phieu_serializer.data,
            'nguoi_nhan_tkct': list(User.objects.filter(role='tkct', is_active=True).values('id', 'username', 'full_name')),
            'nguoi_nhan_dvcm': list(User.objects.filter(role='dvcm', is_active=True, nhan_vien_profile__khoa_id__isnull=False).values('id', 'username', 'full_name', 'nhan_vien_profile__khoa_id')),
        }
        return Response(data, status=status.HTTP_200_OK)

class KyThiAPI(RoleAPIView):
    required_roles = ('tkt',)
    def get(self, request):
        if getattr(settings, 'FIREBASE_READS', False):
            # This is the first read path switched to Firestore.  It returns
            # the same JSON shape as KyThiSerializer without creating fake ORM
            # objects.  Writes remain on Django + optional dual-write until
            # the whole transaction boundary is migrated.
            ky_thi_repo = FirestoreRepository(KyThi)
            ca_thi_repo = FirestoreRepository(CaThi)
            from collections import Counter
            counts = Counter(shift.get('ky_thi_id') for shift in ca_thi_repo.list())
            result = []
            for row in ky_thi_repo.list():
                ky_thi_id = row.get('_source_pk')
                item = {'ma_ky_thi': ky_thi_id}
                for field in KyThi._meta.concrete_fields:
                    if not field.primary_key:
                        item[field.name] = row.get(field.attname)
                item['ca_thi_count'] = counts[ky_thi_id]
                result.append(item)
            return Response(result)
        return Response(KyThiSerializer.listing())

    @transaction.atomic
    def post(self, request):
        form = KyThiForm(request.data)
        if form.is_valid():
            ma_ky_thi = 'KT-' + uuid.uuid4().hex

            def _apply():
                ky_thi = form.save(commit=False)
                ky_thi.pk = ma_ky_thi
                ky_thi.nguoi_tao = request.user
                ky_thi.hoc_ky = semester_code(ky_thi.hoc_ky)
                ky_thi.save(force_insert=True)
                AuditLog.objects.create(actor=request.user, action=f'Tạo kỳ thi {ky_thi.ma_ky_thi}')
                return Response(KyThiSerializer(ky_thi).data, status=status.HTTP_201_CREATED)

            if settings.FIREBASE_NATIVE_PLANNING:
                from .views_common import apply_native_plan
                _, res = apply_native_plan(
                    'exam_create',
                    request.user,
                    tracked=[(KyThi, {'pk': ma_ky_thi})],
                    execute=_apply,
                )
                return res
            return _apply()
        return Response(form.errors, status=status.HTTP_400_BAD_REQUEST)

class CaThiAPI(RoleAPIView):
    required_roles = ('tkt',)
    def get(self, request):
        ky_thi_id = request.query_params.get('ky_thi_id')
        if getattr(settings, 'FIREBASE_READS', False):
            rows = FirestoreRepository(CaThi).list(
                filters={'ky_thi_id': ky_thi_id} if ky_thi_id else None
            )
            result = []
            for row in rows:
                item = {'ma_ca_thi': row.get('_source_pk')}
                for field in CaThi._meta.concrete_fields:
                    if not field.primary_key:
                        item[field.name] = row.get(field.attname)
                result.append(item)
            return Response(result)
        if ky_thi_id:
            ca_this = CaThi.objects.filter(ky_thi_id=ky_thi_id)
        else:
            ca_this = CaThi.objects.all()
        serializer = CaThiSerializer(ca_this, many=True)
        return Response(serializer.data)

    @transaction.atomic
    def post(self, request):
        form = CaThiForm(request.data)
        if form.is_valid():
            ma_ca_thi = 'CA-' + uuid.uuid4().hex

            def _apply():
                ca_thi = form.save(commit=False)
                ca_thi.pk = ma_ca_thi
                ca_thi.save(force_insert=True)
                AuditLog.objects.create(actor=request.user, action=f'Tạo ca thi {ca_thi.ma_ca_thi} cho kỳ thi {ca_thi.ky_thi_id}')
                return Response(CaThiSerializer(ca_thi).data, status=status.HTTP_201_CREATED)

            if settings.FIREBASE_NATIVE_PLANNING:
                from .views_common import apply_native_plan
                _, res = apply_native_plan(
                    'shift_create',
                    request.user,
                    tracked=[(CaThi, {'pk': ma_ca_thi})],
                    execute=_apply,
                )
                return res
            return _apply()
        return Response(form.errors, status=status.HTTP_400_BAD_REQUEST)

_planning_writer = Lock()


def planning_write(method):
    """Queue local SQLite writers before BEGIN IMMEDIATE, never inside an outer transaction."""
    atomic_method = transaction.atomic(method)

    @wraps(method)
    def save(view, request):
        if (connection.vendor == 'sqlite' and not connection.in_atomic_block
                and not settings.FIREBASE_NATIVE_PLANNING):
            with _planning_writer:
                return atomic_method(view, request)
        return atomic_method(view, request)
    return save


class LichThiAPI(RoleAPIView):
    required_roles = ('tkt',)
    def get(self, request):
        if getattr(settings, 'FIREBASE_READS', False):
            lich_rows = FirestoreRepository(LichThi).list()
            lop_rows = FirestoreRepository(LopHocPhan).get_many(r.get('lop_hp_id') for r in lich_rows)
            hp_rows = FirestoreRepository(HocPhan).get_many(r.get('hoc_phan_id') for r in lop_rows.values())
            ca_rows = FirestoreRepository(CaThi).get_many(r.get('ca_thi_id') for r in lich_rows)
            phong_rows = FirestoreRepository(PhongThi).get_many(r.get('phong_thi_id') for r in lich_rows)
            tui_rows = {
                r.get('lich_thi_id'): r for r in FirestoreRepository(TuiBaiThi).list()
            }
            result = []
            for row in lich_rows:
                lop = lop_rows.get(row.get('lop_hp_id'), {})
                hp = hp_rows.get(lop.get('hoc_phan_id'), {})
                ca = ca_rows.get(row.get('ca_thi_id'), {})
                phong = phong_rows.get(row.get('phong_thi_id'), {})
                tui = tui_rows.get(row.get('_source_pk'), {})
                lop_id = row.get('lop_hp_id')
                ca_id = row.get('ca_thi_id')
                phong_id = row.get('phong_thi_id')
                result.append({
                    'ma_lich_thi': row.get('_source_pk'),
                    'lop_hp': f"{hp.get('ten_hoc_phan')} ({lop_id})" if lop_id else None,
                    'ten_hoc_phan': hp.get('ten_hoc_phan', ''),
                    'ca_thi': f"{ca.get('ten_ca')} - {ca.get('ngay_thi')}" if ca_id else None,
                    'phong_thi': phong.get('ten_phong') if phong_id else None,
                    'ngay_thi': ca.get('ngay_thi'),
                    'so_luong_sv': row.get('so_luong_sv', 0),
                    'so_luong_bai': tui.get('so_luong_bai'),
                    'trang_thai_bai_thi': row.get('trang_thai_bai_thi'),
                })
            return Response(result)
        lich_this = LichThi.objects.all().select_related('lop_hp__hoc_phan', 'ca_thi', 'phong_thi', 'tui_bai_thi')
        serializer = LichThiSerializer(lich_this, many=True)
        return Response(serializer.data)

    @planning_write
    def post(self, request):
        form = LapLichThiForm(request.data)
        if form.is_valid():
            cleaned = form.cleaned_data
            ca_thi = cleaned['ca_thi']
            phong_thi = cleaned['phong_thi']
            hoc_phan = cleaned['hoc_phan']
            if not ca_thi.ky_thi_id or not ca_thi.ngay_thi or phong_thi.trang_thai != 'KhaDung':
                return Response({'error':'Ca thi thiếu kỳ/ngày thi hoặc phòng không khả dụng.'}, status=409)
            if ca_thi.ky_thi.trang_thai == 'DaKetThuc':
                return Response({'error': 'Kỳ thi đã kết thúc, không thể lập thêm lịch.'}, status=409)
            if not phong_thi.suc_chua:
                return Response({'error': 'Phòng chưa có sức chứa. Cần cập nhật danh mục trước khi xếp lịch.'}, status=409)
            classes = LopHocPhan.objects.select_for_update().filter(
                hoc_phan=hoc_phan, nam_hoc=ca_thi.ky_thi.nam_hoc)
            if request.data.get('lop_hp'):
                classes = classes.filter(pk=request.data['lop_hp'])
            matching = [c for c in classes if semester_code(c.hoc_ky) == semester_code(ca_thi.ky_thi.hoc_ky)]
            if len(matching) > 1:
                return Response({'error': 'Vui lòng chọn lớp học phần cụ thể.'}, status=400)
            lop_hp = matching[0] if matching else None
            if not lop_hp:
                return Response({'error': 'Học phần chưa có lớp học phần trong kỳ thi.'}, status=status.HTTP_400_BAD_REQUEST)
            conflicts = overlapping_exams(ca_thi)
            if conflicts.filter(phong_thi=phong_thi).exists():
                return Response({'error': 'Phòng thi đã được sử dụng trong ca thi này.'}, status=status.HTTP_409_CONFLICT)
            if conflicts.filter(lop_hp=lop_hp).exists():
                return Response({'error': 'Lớp học phần đã có lịch trong ca thi này.'}, status=status.HTTP_409_CONFLICT)
            replacement = request.data.get('thay_the', False)
            if type(replacement) is not bool:
                return Response({'error': 'Cờ lịch thay thế phải là true hoặc false.'}, status=400)
            if replacement:
                from ..models import HoSoVangThi
                pending = HoSoVangThi.objects.filter(
                    danh_sach_thi_sinh__lich_thi__lop_hp=lop_hp, trang_thai='ChapNhan',
                    thi_sinh_thay_the__isnull=True)
                if not pending.exists() or not not_started(ca_thi.ngay_thi, ca_thi):
                    return Response({'error': 'Cần ca chưa bắt đầu và hồ sơ được duyệt của lớp này.'}, status=409)
            student_ids, review = [], None
            if not replacement:
                candidates, review, block = eligible_enrollments(lop_hp, with_review=True)
                if block:
                    return Response({'error': block}, status=409)
                student_ids = list(candidates.values_list('sinh_vien_id', flat=True))
            if conflicts.filter(danh_sach_thi_sinh__sinh_vien_id__in=student_ids).exists():
                return Response({'error': 'Có sinh viên đã có lịch thi trùng khung giờ.'}, status=409)
            if len(student_ids) > phong_thi.suc_chua:
                return Response({'error': 'Số sinh viên đủ điều kiện vượt sức chứa phòng.'}, status=status.HTTP_400_BAD_REQUEST)
            if not replacement and not student_ids:
                return Response({'error': 'Lớp học phần chưa có sinh viên đủ điều kiện dự thi.'}, status=status.HTTP_400_BAD_REQUEST)
            ma_lich = request.data.get('ma_lich_thi') or f"LT-{timezone.now().strftime('%Y%m%d%H%M%S%f')}"
            if LichThi.objects.filter(pk=ma_lich).exists():
                return Response({'error': 'Mã lịch thi đã tồn tại.'}, status=status.HTTP_409_CONFLICT)
            ma_tui_bai = f'TBT-{uuid.uuid4().hex}'

            def _apply():
                lich = LichThi.objects.create(
                    ma_lich_thi=ma_lich, lop_hp=lop_hp,
                    ca_thi=ca_thi, phong_thi=phong_thi,
                    so_luong_sv=len(student_ids), eligibility_review=review,
                )
                DanhSachThiSinh.objects.bulk_create([
                    DanhSachThiSinh(lich_thi=lich, sinh_vien_id=student_id, sbd=f'SBD-{index:03d}')
                    for index, student_id in enumerate(student_ids, start=1)
                ])
                TuiBaiThi.objects.create(
                    ma_tui_bai=ma_tui_bai, lich_thi=lich,
                    so_luong_bai=len(student_ids), trang_thai='ChoThuHoi',
                )
                AuditLog.objects.create(actor=request.user, action=f'Lập lịch thi {lich.pk} kèm danh sách {len(student_ids)} thí sinh')
                lop_hp.hoc_phan = hoc_phan
                return Response(LichThiSerializer(lich).data, status=status.HTTP_201_CREATED)

            if settings.FIREBASE_NATIVE_PLANNING:
                from .views_common import apply_native_plan
                _, res = apply_native_plan(
                    'schedule_create',
                    request.user,
                    tracked=[
                        (LichThi, {'pk': ma_lich}),
                        (DanhSachThiSinh, {'lich_thi_id': ma_lich}),
                        (TuiBaiThi, {'lich_thi_id': ma_lich}),
                    ],
                    extra_checks=[(CaThi, {'pk': ca_thi.pk}, ['ky_thi_id', 'ngay_thi']), (PhongThi, {'pk': phong_thi.pk}, ['trang_thai', 'suc_chua'])],
                    execute=_apply,
                )
                return res
            return _apply()
        return Response(form.errors, status=status.HTTP_400_BAD_REQUEST)


class XacNhanNhanBaiThiAPI(RoleAPIView):
    required_roles = ('tkt',)

    @transaction.atomic
    def post(self, request, pk):
        if settings.FIREBASE_NATIVE_ATTENDANCE and connection.vendor == 'sqlite':
            with connection.cursor() as cursor:
                cursor.execute('UPDATE khaothi_app_lichthi SET ma_lich_thi=ma_lich_thi WHERE 0')
        lich = LichThi.objects.select_for_update().filter(pk=pk).first()
        if not lich:
            return Response({'error': 'Không tìm thấy lịch thi.'}, status=status.HTTP_404_NOT_FOUND)
        if lich.trang_thai_bai_thi != 'ChoNhanTKT':
            return Response({'error': 'Lịch thi không ở trạng thái chờ xác nhận nhận bài.'}, status=status.HTTP_409_CONFLICT)
        if not lich.danh_sach_thi_sinh.exists():
            return Response({'error': 'Cần bố trí thí sinh trước khi nhận bài.'}, status=409)
        tui_bai = TuiBaiThi.objects.select_for_update().filter(lich_thi=lich, trang_thai='DaThuHoi', so_luong_bai__gt=0).first()
        if not tui_bai:
            return Response({'error': 'Chưa có túi bài đã thu hồi sau chốt ca.'}, status=status.HTTP_409_CONFLICT)
        if settings.FIREBASE_NATIVE_ATTENDANCE:
            from ..services.firestore_attendance import receive_papers, project, AttendanceConflict
            from ..services.firebase_client import FirebaseConfigurationError
            from google.api_core.exceptions import GoogleAPICallError, RetryError
            try:
                project(receive_papers(lich, tui_bai, request.user))
            except AttendanceConflict as exc:
                transaction.set_rollback(True)
                return Response({'error': str(exc)}, status=409)
            except (DatabaseError, FirebaseConfigurationError, GoogleAPICallError, RetryError, ValueError):
                transaction.set_rollback(True)
                return Response({'error': 'Chưa xác nhận được nhận bài trên Firestore. Vui lòng tải lại.'}, status=503)
            return Response({'status': 'success', 'ma_lich_thi': pk, 'trang_thai': 'DaNhanBai'})
        lich.trang_thai_bai_thi = 'DaNhanBai'
        lich.save(update_fields=['trang_thai_bai_thi', 'updated_at'])
        AuditLog.objects.create(actor=request.user, action=f'Xác nhận đã nhận bài thi {lich.pk} từ Hội đồng coi thi')
        return Response({'status': 'success', 'ma_lich_thi': lich.pk, 'trang_thai': lich.trang_thai_bai_thi})

class DonPhucKhaoAPI(RoleAPIView):
    required_roles = ('tkt',)
    def get(self, request):
        trang_thai = request.query_params.get('trang_thai')
        search = request.query_params.get('search')
        if getattr(settings, 'FIREBASE_READS', False):
            rows = FirestoreRepository(DonPhucKhao).list(
                filters={'trang_thai': trang_thai} if trang_thai else None
            )
            return Response(self.firestore_rows(rows, search))
        danh_sach = PhucKhaoService.lay_danh_sach_don(trang_thai=trang_thai, search=search)
        serializer = DonPhucKhaoSerializer(danh_sach, many=True)
        return Response(serializer.data)

    @staticmethod
    def firestore_rows(rows, search=None):
        if not rows:
            return []
        codes = FirestoreRepository(MaPhach).get_many(row.get('ma_phach_id') for row in rows)
        rosters = FirestoreRepository(DanhSachThiSinh).get_many(row.get('thi_sinh_id') for row in codes.values())
        students = FirestoreRepository(SinhVien).get_many([row.get('sinh_vien_id') for row in rows] + [row.get('sinh_vien_id') for row in rosters.values()])
        bags = FirestoreRepository(TuiPhach).get_many(row.get('tui_phach_id') for row in codes.values())
        schedules = FirestoreRepository(LichThi).get_many([row.get('lich_thi_id') for row in rows] + [row.get('lich_thi_id') for row in rosters.values()])
        classes = FirestoreRepository(LopHocPhan).get_many(row.get('lop_hp_id') for row in schedules.values())
        courses = FirestoreRepository(HocPhan).get_many([row.get('hoc_phan_id') for row in rows] + [row.get('hoc_phan_id') for row in classes.values()] + [row.get('hoc_phan_id') for row in bags.values()])
        shifts = FirestoreRepository(CaThi).get_many(row.get('ca_thi_id') for row in schedules.values())
        exams = FirestoreRepository(KyThi).get_many(row.get('ky_thi_id') for row in shifts.values())
        paper_bags = {}
        paper_repository = FirestoreRepository(TuiBaiThi)
        for key in schedules:
            for bag in paper_repository.list(filters={'lich_thi_id': key}, limit=1):
                paper_bags[key] = bag['_source_pk']
        detail_repository = FirestoreRepository(ChiTietGiaoNhan)
        details = []
        for row in rows:
            if row.get('requires_custody'):
                details.extend(detail_repository.list(filters={'don_phuc_khao_id': row['_source_pk']}))
        receipts = FirestoreRepository(PhieuGiaoNhan).get_many(row['phieu_id'] for row in details)
        custody = {}
        for detail in details:
            receipt = receipts.get(detail['phieu_id'], {})
            if detail.get('don_phuc_khao_id') and receipt and receipt['trang_thai'] != 'DaHuy':
                custody.setdefault(detail['don_phuc_khao_id'], {})[receipt['loai_phieu']] = receipt['trang_thai']
        result = []
        for row in rows:
            code = codes.get(row.get('ma_phach_id'), {})
            roster = rosters.get(code.get('thi_sinh_id'), {})
            student = students.get(roster.get('sinh_vien_id') if roster else row.get('sinh_vien_id'), {})
            schedule_id = roster.get('lich_thi_id') if roster else row.get('lich_thi_id')
            schedule = schedules.get(schedule_id, {})
            lop = classes.get(schedule.get('lop_hp_id'), {})
            course = courses.get(lop.get('hoc_phan_id') or bags.get(code.get('tui_phach_id'), {}).get('hoc_phan_id') or row.get('hoc_phan_id'), {})
            shift = shifts.get(schedule.get('ca_thi_id'), {})
            exam = exams.get(shift.get('ky_thi_id'), {})
            if search and search.lower() not in ' '.join(str(value or '') for value in (
                row.get('_source_pk'), row.get('ma_phach_id'), student.get('_source_pk'), student.get('ho_ten'),
            )).lower():
                continue
            item = {'ma_don': row.get('_source_pk')}
            for field in DonPhucKhao._meta.concrete_fields:
                if field.primary_key:
                    continue
                item[field.name] = row.get(field.attname)
            steps = custody.get(row['_source_pk'], {})
            if not row.get('requires_custody'):
                step = 'legacy'
            elif not row.get('ngay_rut_bai'):
                step = 'withdraw'
            elif not row.get('nguoi_cham_phuc_khao_id'):
                step = 'assign'
            elif 'TKT_TO_DVCM_PHUC_KHAO' not in steps:
                step = 'send'
            elif steps['TKT_TO_DVCM_PHUC_KHAO'] != 'DaHoanTat':
                step = 'receive'
            elif 'DVCM_TO_TKT_PHUC_KHAO' not in steps:
                step = 'grade'
            else:
                step = 'approve' if steps['DVCM_TO_TKT_PHUC_KHAO'] == 'DaHoanTat' else 'return'
            item.update({
                'bai_thi': code.get('thi_sinh_id'),
                'tui_phach': code.get('tui_phach_id'),
                'tui_bai_thi': paper_bags.get(schedule_id),
                'hoc_ky': exam.get('hoc_ky'),
                'dot_thi': exam.get('dot_thi'),
                'ma_phach': {field.name: code.get(field.attname) for field in MaPhach._meta.concrete_fields} if code else None,
                'hoc_phan': f"{course.get('ten_hoc_phan')} ({course.get('_source_pk')})" if course else None,
                'sinh_vien': f"{student.get('ho_ten')} ({student.get('_source_pk')})" if student else None,
                'lich_thi': schedule_id,
                'buoc_xu_ly': step,
            })
            result.append(item)
        result.sort(key=lambda item: item.get('ngay_tao') or '', reverse=True)
        return result

    def post(self, request):
        from ..services.firebase_client import FirebaseConfigurationError
        from ..services.firestore_attendance import AttendanceConflict
        from google.api_core.exceptions import GoogleAPICallError, RetryError
        try:
            if not isinstance(request.data, dict):
                return Response({'error': 'Hồ sơ không hợp lệ.'}, status=400)
            don, created = PhucKhaoService.tao_don_phuc_khao(request.user, request.data)
            serializer = DonPhucKhaoSerializer(don)
            return Response(serializer.data, status=201 if created else 200)
        except AttendanceConflict as e:
            return Response({'error': str(e)}, status=409)
        except (DatabaseError, FirebaseConfigurationError, GoogleAPICallError, RetryError):
            return Response({'error': 'Chưa xác nhận được hồ sơ phúc khảo trên Firestore.'}, status=503)
        except (ValueError, TypeError) as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)

class DonPhucKhaoDetailAPI(RoleAPIView):
    required_roles = ('tkt',)
    def get(self, request, pk):
        if settings.FIREBASE_READS:
            row = FirestoreRepository(DonPhucKhao).get(pk)
            if not row:
                return Response({'error': 'Không tìm thấy đơn phúc khảo'}, status=404)
            return Response(DonPhucKhaoAPI.firestore_rows([row])[0])
        try:
            don = DonPhucKhao.objects.get(ma_don=pk)
            serializer = DonPhucKhaoSerializer(don)
            return Response(serializer.data)
        except DonPhucKhao.DoesNotExist:
            return Response({"error": "Không tìm thấy đơn phúc khảo"}, status=status.HTTP_404_NOT_FOUND)

    @transaction.atomic
    def put(self, request, pk):
        from ..services.firebase_client import FirebaseConfigurationError
        from ..services.firestore_attendance import AttendanceConflict
        from google.api_core.exceptions import GoogleAPICallError, RetryError
        if settings.FIREBASE_NATIVE_APPEALS:
            from ..services.firestore_scores import lock_writer
            lock_writer()
        try:
            action = request.data.get('action')
            if action == 'withdraw':
                don = DonPhucKhao.objects.select_for_update().get(ma_don=pk)
                if don.trang_thai != 'ChoXuLy':
                    return Response({'error': 'Đơn phúc khảo không ở trạng thái chờ rút bài.'}, status=status.HTTP_409_CONFLICT)
                if settings.FIREBASE_NATIVE_APPEALS:
                    from ..services.firestore_appeals import withdraw
                    from .views_common import apply_native_score
                    apply_native_score(withdraw, don, request.user)
                    don.refresh_from_db()
                    return Response(DonPhucKhaoSerializer(don).data)
                don.trang_thai = 'DangXuLy'
                don.ngay_rut_bai = timezone.now()
                don.save(update_fields=['trang_thai', 'ngay_rut_bai', 'updated_at'])
                return Response(DonPhucKhaoSerializer(don).data)
            if action == 'approve':
                return Response({'error': 'Phê duyệt phúc khảo thuộc quyền Lãnh đạo phòng.'}, status=status.HTTP_403_FORBIDDEN)
            else:
                if set(request.data) - {'diem_1', 'diem_2', 'diem_cuoi', 'file_bien_ban'}:
                    return Response({'error': 'Dữ liệu chấm không hợp lệ.'}, status=400)
                don = PhucKhaoService.luu_diem_phuc_khao(ma_don=pk, actor=request.user, **request.data)
                if not settings.FIREBASE_NATIVE_APPEALS:
                    AuditLog.objects.create(actor=request.user, action=f'Ghi điểm phúc khảo {pk}')
            
            serializer = DonPhucKhaoSerializer(don)
            return Response(serializer.data)
        except DonPhucKhao.DoesNotExist:
            return Response({"error": "Không tìm thấy đơn phúc khảo"}, status=status.HTTP_404_NOT_FOUND)
        except AttendanceConflict as e:
            transaction.set_rollback(True)
            return Response({'error': str(e)}, status=409)
        except (DatabaseError, FirebaseConfigurationError, GoogleAPICallError, RetryError):
            transaction.set_rollback(True)
            return Response({'error': 'Chưa xác nhận được hồ sơ phúc khảo trên Firestore.'}, status=503)
        except (ValueError, TypeError) as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)

class PhieuGiaoNhanAPI(RoleAPIView):
    required_roles = ('tkt', 'tkct', 'dvcm', 'gv')
    def post(self, request, *args, **kwargs):
        from google.api_core.exceptions import GoogleAPICallError, RetryError
        from ..services.firebase_client import FirebaseConfigurationError
        try:
            phieu = GiaoNhanTKTService.tao_phieu_giao_nhan(
                nguoi_giao=request.user,
                data={key: request.data[key] for key in request.data if key not in request.FILES},
                files=request.FILES
            )
            serializer = PhieuGiaoNhanSerializer(phieu)
            return Response(serializer.data, status=status.HTTP_201_CREATED)
        except ValueError as e:
            return Response({"error": str(e)}, status=status.HTTP_400_BAD_REQUEST)
        except APIException:
            raise
        except (DatabaseError, GoogleAPICallError, RetryError, FirebaseConfigurationError):
            return Response({'error': 'Chưa xác nhận được tạo phiếu giao nhận. Vui lòng tải lại.'}, status=503)
        except Exception as e:
            return Response({"error": "Lỗi không xác định: " + str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR)

class XacNhanPhieuAPI(RoleAPIView):
    required_roles = ('tkt', 'tkct', 'dvcm', 'gv')
    def post(self, request, pk):
        from google.api_core.exceptions import GoogleAPICallError, RetryError
        from ..services.firebase_client import FirebaseConfigurationError
        try:
            if request.user.role in ('gv', 'dvcm') and not request.user.check_password(request.data.get('password')):
                return Response({'error': 'Mật khẩu không chính xác.'}, status=status.HTTP_401_UNAUTHORIZED)
            phieu = GiaoNhanTKTService.xac_nhan_nhan_phieu(ma_phieu=pk, nguoi_xac_nhan=request.user)
            serializer = PhieuGiaoNhanSerializer(phieu)
            return Response(serializer.data, status=status.HTTP_200_OK)
        except PhieuGiaoNhan.DoesNotExist:
            return Response({"error": "Không tìm thấy phiếu giao nhận."}, status=status.HTTP_404_NOT_FOUND)
        except PermissionError as e:
            return Response({"error": str(e)}, status=status.HTTP_403_FORBIDDEN)
        except ValueError as e:
            return Response({"error": str(e)}, status=status.HTTP_409_CONFLICT)
        except (DatabaseError, GoogleAPICallError, RetryError, FirebaseConfigurationError):
            return Response({'error': 'Chưa xác nhận được phiếu giao nhận. Vui lòng tải lại.'}, status=503)

class TuChoiPhieuAPI(RoleAPIView):
    required_roles = ('tkt', 'tkct', 'dvcm', 'gv')

    @transaction.atomic
    def post(self, request, pk):
        reason = request.data.get('ly_do')
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 1000:
            return Response({'error': 'Vui lòng nhập lý do từ chối, tối đa 1000 ký tự.'}, status=status.HTTP_400_BAD_REQUEST)
        if settings.FIREBASE_NATIVE_HANDOVER and connection.vendor == 'sqlite':
            with connection.cursor() as cursor:
                cursor.execute('UPDATE khaothi_app_phieugiaonhan SET ma_phieu=ma_phieu WHERE 0')
        phieu = PhieuGiaoNhan.objects.select_for_update().filter(pk=pk).first()
        if not phieu:
            return Response({'error': 'Không tìm thấy phiếu.'}, status=status.HTTP_404_NOT_FOUND)
        if phieu.nguoi_nhan_id != request.user.pk:
            return Response({'error': 'Chỉ người nhận được chỉ định mới có thể từ chối.'}, status=status.HTTP_403_FORBIDDEN)
        if phieu.trang_thai != 'ChoXacNhan':
            return Response({'error': 'Phiếu không ở trạng thái chờ xác nhận.'}, status=status.HTTP_409_CONFLICT)
        if settings.FIREBASE_NATIVE_HANDOVER:
            from ..services.firestore_handover import reject
            from ..services.firestore_attendance import project, AttendanceConflict
            from ..services.firebase_client import FirebaseConfigurationError
            from google.api_core.exceptions import GoogleAPICallError, RetryError
            try:
                project(reject(phieu, request.user, reason.strip()))
            except AttendanceConflict as exc:
                transaction.set_rollback(True)
                return Response({'error': str(exc)}, status=409)
            except (DatabaseError, FirebaseConfigurationError, GoogleAPICallError, RetryError, ValueError):
                transaction.set_rollback(True)
                return Response({'error': 'Chưa xác nhận được từ chối phiếu. Vui lòng tải lại.'}, status=503)
            return Response({'status': 'success'})
        phieu.trang_thai = 'DaHuy'
        phieu.nguoi_xac_nhan = request.user
        phieu.ngay_xac_nhan = timezone.now()
        phieu.log_xac_nhan = (phieu.log_xac_nhan or '') + f'Từ chối bởi {request.user.username}: {reason.strip()}\n'
        phieu.save(update_fields=['trang_thai', 'nguoi_xac_nhan', 'ngay_xac_nhan', 'log_xac_nhan', 'updated_at'])
        if phieu.loai_phieu == 'TKT_TO_DVCM_PHUC_KHAO':
            DonPhucKhao.objects.filter(
                giao_nhan_chi_tiet__phieu=phieu,
                trang_thai='DangXuLy',
            ).update(trang_thai='ChoXuLy', ngay_rut_bai=None, nguoi_cham_phuc_khao=None)
        AuditLog.objects.create(actor=request.user, action=f'Từ chối phiếu giao nhận {phieu.pk}')
        return Response({'status': 'success'})

class ExamReadinessAPI(RoleAPIView):
    required_roles = ('tkt', 'cvht')

    def get(self, request):
        from ..services.readiness import preparation_report
        key = request.query_params.get('ky_thi')
        if settings.FIREBASE_READS:
            from ..services.readiness import firestore_preparation_report
            data = firestore_preparation_report(key)
            return Response(data) if data is not None else Response({'error': 'Không tìm thấy kỳ thi.'}, status=404)
        exam = KyThi.objects.filter(pk=key).first() if key else None
        if key and not exam:
            return Response({'error': 'Không tìm thấy kỳ thi.'}, status=404)
        return Response(preparation_report(exam))


class DashboardTKTAPI(RoleAPIView):
    required_roles = ('tkt',)

    def get(self, request):
        from ..models import KyThi, LopHocPhan, PhieuGiaoNhan, DonPhucKhao
        if getattr(settings, 'FIREBASE_READS', False):
            exams = FirestoreRepository(KyThi).list(filters={'trang_thai': 'DangDienRa'})
            classes = FirestoreRepository(LopHocPhan).list()
            schedules = FirestoreRepository(LichThi).list()
            scheduled_classes = {row.get('lop_hp_id') for row in schedules}
            appeals = FirestoreRepository(DonPhucKhao).list(filters={'trang_thai': 'ChoXuLy'})
            bags = FirestoreRepository(TuiBaiThi).list()
            schedule_ids = {
                row.get('_source_pk') for row in schedules
                if row.get('trang_thai_bai_thi') == 'ChoNhanTKT'
            }
            collections = [row for row in bags
                           if row.get('lich_thi_id') in schedule_ids
                           and row.get('trang_thai') == 'DaThuHoi'
                           and (row.get('so_luong_bai') or 0) > 0]
            receipts = FirestoreRepository(PhieuGiaoNhan).list(
                filters={'nguoi_nhan_id': request.user.pk, 'trang_thai': 'ChoXacNhan'}
            )
            return Response({
                'exams': len(exams),
                'classes': sum(1 for row in classes if row.get('_source_pk') not in scheduled_classes),
                'appeals': len(appeals),
                'collections': len(collections),
                'receipts': len(receipts),
            })
        return Response({
            'exams': KyThi.objects.filter(trang_thai='DangDienRa').count(),
            'classes': LopHocPhan.objects.filter(lich_thi__isnull=True).count(),
            'appeals': DonPhucKhao.objects.filter(trang_thai='ChoXuLy').count(),
            'collections': pending_collections().count(),
            'receipts': PhieuGiaoNhan.objects.filter(nguoi_nhan=request.user, trang_thai='ChoXacNhan').count(),
        })


def active_invigilators():
    return PhanCongCoiThi.objects.filter(trang_thai='HieuLuc').select_related('can_bo__khoa', 'can_bo__bo_mon__khoa', 'lich_thi__lop_hp__hoc_phan', 'lich_thi__phong_thi', 'lich_thi__ca_thi__ky_thi').order_by('pk')


class InvigilationReportAPI(RoleAPIView):
    required_roles = ('tkt',)

    def get(self, request):
        from ..services.invigilation_report import build_report, firestore_assignments
        if settings.FIREBASE_READS:
            assignments = firestore_assignments(request.query_params)
        else:
            assignments = active_invigilators().select_related(None).select_related(
                'can_bo__khoa', 'can_bo__bo_mon__khoa', 'lich_thi__ca_thi__ky_thi')
            for key, field in (('ma_ky_thi', 'lich_thi__ca_thi__ky_thi_id'),
                               ('hoc_ky', 'lich_thi__ca_thi__ky_thi__hoc_ky')):
                if request.query_params.get(key):
                    assignments = assignments.filter(**{field: request.query_params[key]})
        return build_report(assignments, request.query_params)


class CanBoCoiThiAPI(RoleAPIView):
    required_roles = ('tkt',)
    def get(self, request):
        panel = request.query_params.get('scope') == 'panel'
        if getattr(settings, 'FIREBASE_READS', False):
            assignments = FirestoreRepository(PhanCongCoiThi).list(filters={'trang_thai': 'HieuLuc'})
            if settings.FIREBASE_NATIVE_INVIGILATION:
                from ..services.firestore_invigilation import overlay_confirmations
                overlay_confirmations(assignments)
            lecturers = {r.get('_source_pk'): r for r in FirestoreRepository(GiangVien).list()}
            users = FirestoreRepository(User).get_many(r.get('user_id') for r in lecturers.values())
            schedules = {r.get('_source_pk'): r for r in FirestoreRepository(LichThi).list()}
            from ..models import Khoa
            assigned = {r.get('lich_thi_id') for r in assignments}
            needed = [s for key, s in schedules.items()
                      if key in assigned or s.get('trang_thai_bai_thi') == 'ChuaNhanBai']
            shifts = FirestoreRepository(CaThi).get_many(s.get('ca_thi_id') for s in needed)
            rooms = FirestoreRepository(PhongThi).get_many(schedules.get(k, {}).get('phong_thi_id') for k in assigned)
            classes = FirestoreRepository(LopHocPhan).get_many(s.get('lop_hp_id') for s in needed)
            courses = FirestoreRepository(HocPhan).get_many(c.get('hoc_phan_id') for c in classes.values())
            exams = FirestoreRepository(KyThi).get_many(s.get('ky_thi_id') for s in shifts.values())
            staff = [lecturers.get(k, {}) for k in {r.get('can_bo_id') for r in assignments}]
            departments = FirestoreRepository(BoMon).get_many(g.get('bo_mon_id') for g in staff)
            def faculty_id(g):
                return departments.get(g.get('bo_mon_id'), {}).get('khoa_id') or g.get('khoa_id')
            faculties = FirestoreRepository(Khoa).get_many(faculty_id(g) for g in staff)
            assignment_data = []
            shifts_data = []
            for row in assignments:
                lecturer = lecturers.get(row.get('can_bo_id'), {})
                schedule = schedules.get(row.get('lich_thi_id'), {})
                shift = shifts.get(schedule.get('ca_thi_id'), {})
                room = rooms.get(schedule.get('phong_thi_id'), {})
                exam = exams.get(shift.get('ky_thi_id'), {})
                lop = classes.get(schedule.get('lop_hp_id'), {})
                course = courses.get(lop.get('hoc_phan_id'), {})
                if not panel:
                    assignment_data.append(dict(row, ma_phan_cong=row.get('_source_pk'), can_bo=row.get('can_bo_id'), lich_thi=row.get('lich_thi_id')))
                shifts_data.append({
                    'ma_ky_thi': exam.get('_source_pk'), 'nam_hoc': exam.get('nam_hoc'),
                    'hours': float(row.get('actual_hours') or 0), 'confirmed': row.get('is_confirmed'),
                    'ma_gv': row.get('can_bo_id'), 'ho_ten': lecturer.get('ho_ten'),
                    'khoa': faculties.get(faculty_id(lecturer), {}).get('ten_khoa', ''),
                    'hoc_ky': exam.get('hoc_ky'), 'ky_thi': exam.get('ten_ky_thi'),
                    'ngay': shift.get('ngay_thi'), 'ca': shift.get('ten_ca'),
                    'phong': room.get('ten_phong'), 'vai_tro': row.get('vai_tro'),
                    'mon': course.get('ten_hoc_phan', ''), 'start': shift.get('gio_bat_dau'),
                    'end': shift.get('gio_ket_thuc'),
                })
            candidates = []
            for lecturer in lecturers.values():
                account = users.get(lecturer.get('user_id'), {})
                if account.get('role') == 'gv' and account.get('is_active') is not False:
                    candidates.append({'ma_giang_vien': lecturer.get('_source_pk'), 'ho_ten': lecturer.get('ho_ten')})
            exam_data = []
            for schedule in schedules.values():
                if schedule.get('trang_thai_bai_thi') == 'ChuaNhanBai':
                    shift = shifts.get(schedule.get('ca_thi_id'), {})
                    if panel and (schedule.get('_source_pk') in assigned or
                                  exams.get(shift.get('ky_thi_id'), {}).get('trang_thai') == 'DaKetThuc'):
                        continue
                    lop = classes.get(schedule.get('lop_hp_id'), {})
                    exam_data.append({'ma_lich_thi': schedule.get('_source_pk'), 'so_luong_sv': schedule.get('so_luong_sv'),
                                      'trang_thai_bai_thi': schedule.get('trang_thai_bai_thi'),
                                      'ten_hoc_phan': courses.get(lop.get('hoc_phan_id'), {}).get('ten_hoc_phan', ''),
                                      'ngay_thi': shift.get('ngay_thi')})
            return Response({'assignments': assignment_data, 'shifts': shifts_data, 'exams': exam_data, 'candidates': candidates})
        phan_cong_list = active_invigilators()
        pending = LichThi.objects.filter(trang_thai_bai_thi='ChuaNhanBai')
        if panel:
            from django.db.models import F
            assignments = []
            pending = pending.exclude(ca_thi__ky_thi__trang_thai='DaKetThuc').exclude(
                phan_cong_coi_thi__trang_thai='HieuLuc')
            exams = list(pending.values('ma_lich_thi', ten_hoc_phan=F('lop_hp__hoc_phan__ten_hoc_phan'),
                                        ngay_thi=F('ca_thi__ngay_thi')))
        else:
            phan_cong_list = phan_cong_list.select_related('lich_thi__tui_bai_thi')
            assignments = PhanCongCoiThiSerializer(phan_cong_list, many=True).data
            exams = LichThiSerializer(pending.select_related('lop_hp__hoc_phan', 'ca_thi', 'phong_thi', 'tui_bai_thi'), many=True).data
        return Response({
            'assignments': assignments,
            'shifts': [{
                'ma_ky_thi': pc.lich_thi.ky_thi_id, 'nam_hoc': pc.lich_thi.ky_thi.nam_hoc,
                'hours': float(pc.actual_hours), 'confirmed': pc.is_confirmed, 'ma_gv': pc.can_bo_id, 'ho_ten': pc.can_bo.ho_ten,
                'khoa': pc.can_bo.effective_khoa.ten_khoa if pc.can_bo.effective_khoa_id else '',
                'hoc_ky': pc.lich_thi.ky_thi.hoc_ky, 'ky_thi': pc.lich_thi.ky_thi.ten_ky_thi,
                'ngay': pc.lich_thi.ngay_thi, 'ca': str(pc.lich_thi.ca_thi.ten_ca),
                'phong': pc.lich_thi.phong_thi.ten_phong, 'vai_tro': pc.vai_tro,
                'mon': pc.lich_thi.lop_hp.hoc_phan.ten_hoc_phan if pc.lich_thi.lop_hp_id else '',
                'start': pc.lich_thi.ca_thi.gio_bat_dau, 'end': pc.lich_thi.ca_thi.gio_ket_thuc,
            } for pc in phan_cong_list],
            'exams': exams,
            'candidates': list(available_lecturers().values('ma_giang_vien', 'ho_ten')),
        })

    @planning_write
    def post(self, request):
        lich = LichThi.objects.select_for_update().select_related('ca_thi').filter(
            pk=request.data.get('lich_thi'), trang_thai_bai_thi='ChuaNhanBai'
        ).exclude(ca_thi__ky_thi__trang_thai='DaKetThuc').first()
        if not lich:
            return Response({'error': 'Không tìm thấy lịch có thể phân công trong kỳ thi còn mở.'}, status=status.HTTP_404_NOT_FOUND)
        gv_codes = [request.data.get('can_bo_1'), request.data.get('can_bo_2')]
        if not all(isinstance(code, str) and code for code in gv_codes) or gv_codes[0] == gv_codes[1]:
            return Response({'error': 'Cần chọn hai giảng viên khác nhau.'}, status=status.HTTP_400_BAD_REQUEST)
        if PhanCongCoiThi.objects.filter(lich_thi=lich, trang_thai='HieuLuc').exists():
            return Response({'error': 'Lịch thi đã có phân công coi thi.'}, status=status.HTTP_409_CONFLICT)
        teachers = list(available_lecturers().select_for_update().filter(ma_giang_vien__in=gv_codes).order_by('pk'))
        by_code = {teacher.ma_giang_vien: teacher for teacher in teachers}
        if len(by_code) != 2:
            return Response({'error': 'Có giảng viên không tồn tại hoặc chưa có tài khoản đang hoạt động.'}, status=status.HTTP_400_BAD_REQUEST)
        if busy_invigilators(lich.ca_thi, teachers):
            return Response({'error': 'Giảng viên đã được phân công lịch khác trùng khung giờ.'}, status=status.HTTP_409_CONFLICT)
        def _apply():
            created = [
                PhanCongCoiThi.objects.create(
                    lich_thi=lich, can_bo=by_code[code], vai_tro=f'Cán bộ coi thi {index}',
                )
                for index, code in enumerate(gv_codes, start=1)
            ]
            AuditLog.objects.create(actor=request.user, action=f'Phân công {len(created)} cán bộ coi thi cho lịch {lich.pk}')
            return Response({'status': 'success', 'count': len(created)}, status=status.HTTP_201_CREATED)

        if settings.FIREBASE_NATIVE_PLANNING:
            from .views_common import apply_native_plan
            _, res = apply_native_plan(
                'invigilator_assign',
                request.user,
                tracked=[(PhanCongCoiThi, {'lich_thi_id': lich.pk})],
                extra_checks=[(LichThi, {'pk': lich.pk}, ['trang_thai_bai_thi'])],
                execute=_apply,
            )
            return res
        return _apply()

class DanhSachDuThiAPI(RoleAPIView):
    required_roles = ('tkt',)
    def get(self, request):
        lich_id = request.query_params.get('ma_lich_thi')
        if not lich_id:
            return Response({'error': 'Thiếu ma_lich_thi.'}, status=status.HTTP_400_BAD_REQUEST)
        if getattr(settings, 'FIREBASE_READS', False):
            lich_repo = FirestoreRepository(LichThi)
            if not lich_repo.get(lich_id):
                return Response({'error': 'Không tìm thấy lịch thi.'}, status=status.HTTP_404_NOT_FOUND)
            rows = FirestoreRepository(DanhSachThiSinh).list(filters={'lich_thi_id': lich_id})
            students = {r.get('_source_pk'): r for r in FirestoreRepository(SinhVien).list()}
            codes = {
                r.get('thi_sinh_id'): r.get('ma_phach')
                for r in FirestoreRepository(MaPhach).list()
            }
            result = []
            for row in sorted(rows, key=lambda item: item.get('sbd') or ''):
                student_id = row.get('sinh_vien_id')
                student = students.get(student_id, {})
                result.append({
                    'sinh_vien_id': student_id,
                    'sinh_vien__ma_sinh_vien': student_id,
                    'sinh_vien__ho_ten': student.get('ho_ten'),
                    'sbd': row.get('sbd'),
                    'trang_thai_diem_danh': row.get('trang_thai_diem_danh'),
                    'sbd_ma_phach': codes.get(row.get('_source_pk')),
                })
            return Response(result)
        if not LichThi.objects.filter(pk=lich_id).exists():
            return Response({'error': 'Không tìm thấy lịch thi.'}, status=status.HTTP_404_NOT_FOUND)
        rows = DanhSachThiSinh.objects.filter(lich_thi_id=lich_id).order_by('sbd').values(
            'sinh_vien_id', 'sinh_vien__ma_sinh_vien', 'sinh_vien__ho_ten', 'sbd', 'trang_thai_diem_danh'
        )
        rows = rows.annotate(sbd_ma_phach=F('ma_phach__ma_phach'))
        return Response(list(rows))

class NhapDiemSBDAPI(RoleAPIView):
    required_roles = ('tkt',)
    def post(self, request):
        return Response({'error': 'Nghiệp vụ nhập điểm theo SBD chưa được bật; chỉ cho phép nhập theo mã phách sau đối soát.'}, status=status.HTTP_501_NOT_IMPLEMENTED)

class NhapDiemPhachAPI(RoleAPIView):
    required_roles = ('tkt',)

    def post(self, request):
        try:
            with transaction.atomic():
                key = request.data['ma_tui_phach']
                scores = request.data['du_lieu_diem']
                if not isinstance(scores, dict):
                    raise ValueError('Dữ liệu đối soát không hợp lệ.')
                if settings.FIREBASE_NATIVE_SCORES:
                    _lock_score_writer()
                    bag = TuiPhach.objects.select_for_update().filter(pk=key).first()
                    if not bag:
                        raise ValueError('Không tìm thấy túi phách.')
                    return _native_reconciliation(bag, request.user, 'reconcile', supplied=scores, legacy=True)
                result = DoiSoatTKTService.doi_soat_diem_lan_2(key, scores)
                if not result['mismatched']:
                    DoiSoatTKTService.khop_phach_tu_dong(key)
                AuditLog.objects.create(actor=request.user, action=f'Đối soát túi {key}: {result}')
            return Response(result)
        except (KeyError, ValueError, TypeError) as exc:
            return Response({'error': str(exc)}, status=status.HTTP_400_BAD_REQUEST)


class DoiSoatDiemAPI(RoleAPIView):
    required_roles = ('tkt',)

    @transaction.atomic
    def post(self, request, pk):
        if settings.FIREBASE_NATIVE_SCORES:
            _lock_score_writer()
        tui = TuiPhach.objects.select_for_update().filter(pk=pk).first()
        if not tui:
            return Response({'error': 'Không tìm thấy túi phách.'}, status=status.HTTP_404_NOT_FOUND)
        if tui.trang_thai != 'ChoKhopDiem':
            return Response({'error': 'Túi không ở trạng thái chờ khớp điểm.'}, status=status.HTTP_409_CONFLICT)
        phachs = list(tui.danh_sach_phach.all())
        if not phachs:
            return Response({'error': 'Túi không có mã phách.'}, status=status.HTTP_400_BAD_REQUEST)
        scores = {}
        for score in DiemThi.objects.filter(ma_phach__tui_phach=tui, lan_cham__in=(1, 2), diem__isnull=False):
            scores.setdefault(score.ma_phach_id, {})[f'lan_{score.lan_cham}'] = score.diem
        if any(set(scores.get(mp.pk, {})) != {'lan_1', 'lan_2'} for mp in phachs):
            return Response({'error': 'Chưa có đủ điểm của cả hai lần chấm.'}, status=status.HTTP_409_CONFLICT)
        if settings.FIREBASE_NATIVE_SCORES:
            return _native_reconciliation(tui, request.user, 'reconcile', supplied=scores)
        try:
            result = DoiSoatTKTService.doi_soat_diem_lan_2(tui.pk, scores)
            if not result['mismatched']:
                DoiSoatTKTService.khop_phach_tu_dong(tui.pk)
        except (ValueError, TypeError) as exc:
            transaction.set_rollback(True)
            return Response({'error': str(exc)}, status=status.HTTP_400_BAD_REQUEST)
        AuditLog.objects.create(actor=request.user, action=f'Đối soát túi {tui.pk}: {result}')
        tui.refresh_from_db()
        return Response({'matched': result['matched'], 'mismatched': result['mismatched'], 'trang_thai': tui.trang_thai})


class ReviewMismatchAPI(RoleAPIView):
    required_roles = ('tkt',)

    @transaction.atomic
    def post(self, request, pk):
        from ..models import DoiSoatDiem
        if settings.FIREBASE_NATIVE_SCORES:
            _lock_score_writer()
        bag = TuiPhach.objects.select_for_update().filter(pk=pk).first()
        if not bag:
            return Response({'error': 'Không tìm thấy túi phách.'}, status=404)
        rows = DoiSoatDiem.objects.filter(ma_phach__tui_phach=bag, trang_thai='Lech')
        if bag.trang_thai != 'ChoKhopDiem' or not rows.exists():
            return Response({'error': 'Không có mã phách lệch điểm chờ yêu cầu rà soát.'}, status=409)
        if settings.FIREBASE_NATIVE_SCORES:
            return _native_reconciliation(bag, request.user, 'review')
        count = rows.update(trang_thai='YeuCauRaSoat', nguoi_doi_soat=request.user,
                            ngay_doi_soat=timezone.now(), updated_at=timezone.now())
        AuditLog.objects.create(actor=request.user, action=f'Yêu cầu rà soát {count} mã lệch điểm của túi {pk}')
        return Response({'count': count})


class HoiPhachAPI(RoleAPIView):
    required_roles = ('tkt',)

    @transaction.atomic
    def post(self, request, pk):
        try:
            if settings.FIREBASE_NATIVE_SCORES:
                _lock_score_writer()
                bag = TuiPhach.objects.select_for_update().get(pk=pk)
                return _native_reconciliation(bag, request.user, 'restore')
            result = DoiSoatTKTService.hoi_phach(pk, request.user)
            AuditLog.objects.create(actor=request.user, action=f'Hồi phách túi {pk}: {result["updated"]} thí sinh')
            return Response(result)
        except TuiPhach.DoesNotExist:
            return Response({'error': 'Không tìm thấy túi phách.'}, status=status.HTTP_404_NOT_FOUND)
        except ValueError as exc:
            return Response({'error': str(exc)}, status=status.HTTP_409_CONFLICT)


def _lock_score_writer():
    if connection.vendor == 'sqlite':
        with connection.cursor() as cursor:
            cursor.execute('UPDATE khaothi_app_tuiphach SET ma_tui=ma_tui WHERE 0')


def _native_reconciliation(bag, actor, operation, *, supplied=None, legacy=False):
    from ..services.firestore_reconciliation import reconcile, request_review, restore
    from ..services.firestore_attendance import AttendanceConflict, project
    from ..services.firebase_client import FirebaseConfigurationError
    from google.api_core.exceptions import GoogleAPICallError, RetryError
    try:
        if operation == 'reconcile':
            event = reconcile(bag, actor, supplied)
        elif operation == 'review':
            event = request_review(bag, actor)
        else:
            event = restore(bag, actor)
        project(event)
    except AttendanceConflict as exc:
        transaction.set_rollback(True)
        return Response({'error': str(exc)}, status=409)
    except (DatabaseError, FirebaseConfigurationError, GoogleAPICallError, RetryError):
        transaction.set_rollback(True)
        return Response({'error': 'Chưa xác nhận được hồ sơ trên Firestore. Vui lòng tải lại.'}, status=503)
    except (ValueError, TypeError) as exc:
        transaction.set_rollback(True)
        return Response({'error': str(exc)}, status=400 if operation == 'reconcile' else 409)
    result = event['result']
    if operation == 'reconcile' and not legacy:
        return Response({'matched': result['matched'], 'mismatched': result['mismatched'], 'trang_thai': event['state']})
    return Response(result)


def visible_papers(user):
    papers = DeThi.objects.filter(hoc_phan__in=exam_courses(user))
    if user.role == 'gv':
        papers = papers.filter(Q(nguoi_tao=user) | Q(
            nguoi_tao__isnull=True, pk__in=NopDeThi.objects.filter(nguoi_nop=user).values('de_thi_id')))
    return papers


def paper_exam(key, course, user):
    exam = KyThi.objects.filter(pk=key).first() if isinstance(key, str) else None
    if not exam:
        raise ValidationError({'error': 'Chọn kỳ thi có trong danh mục.'})
    classes = LopHocPhan.objects.filter(hoc_phan=course, nam_hoc=exam.nam_hoc)
    if user.role == 'gv':
        classes = classes.filter(giang_vien__user=user)
    if not any(semester_code(term) == semester_code(exam.hoc_ky) for term in classes.values_list('hoc_ky', flat=True)):
        raise ValidationError({'error': 'Không có lớp học phần phù hợp với học kỳ, năm học và phạm vi phụ trách.'})
    return exam


def record_code(raw):
    key = raw.strip() if isinstance(raw, str) else ''
    if not key or len(key) > 50 or '/' in key or '\\' in key or key in ('.', '..') or not key.isprintable():
        raise ValidationError({'error': 'Mã phải có từ 1 đến 50 ký tự và không chứa dấu gạch chéo.'})
    return key


def positive_quantity(raw):
    value = str(raw).strip()
    if not value.isascii() or not value.isdecimal() or len(value) > 10 or not 1 <= int(value) <= 2147483647:
        raise ValidationError({'error': 'Số bản in phải là số nguyên dương hợp lệ.'})
    return int(value)


class DeThiAPI(RoleAPIView):
    required_roles = ('tkt', 'dvcm', 'gv', 'ldp')

    def get(self, request):
        if settings.FIREBASE_READS:
            permitted = set(visible_papers(request.user).values_list('pk', flat=True))
            papers = [row for row in FirestoreRepository(DeThi).list() if row['_source_pk'] in permitted]
            courses = {row['_source_pk']: row for row in FirestoreRepository(HocPhan).list()}
            exams = {row['_source_pk']: row for row in FirestoreRepository(KyThi).list()}
            users = {row['_source_pk']: row for row in FirestoreRepository(User).list()}
            submissions = {}
            for row in FirestoreRepository(NopDeThi).list():
                submissions.setdefault(row['de_thi_id'], []).append(row)
            reviews = {}
            for row in FirestoreRepository(RaSoatDeThi).list():
                reviews.setdefault(row['de_thi_id'], []).append(row)
            result = []
            for paper in sorted(papers, key=lambda row: row['created_at'], reverse=True):
                key = paper['_source_pk']
                submitted = submissions.get(key, [])
                latest = max(submitted, key=lambda row: row['_source_pk'], default={})
                review = max(reviews.get(key, []), key=lambda row: row['_source_pk'], default={})
                exam = exams.get(paper['ky_thi_id'], {})
                approver = users.get(paper['nguoi_duyet_id'], {})
                can_read = request.user.role in ('dvcm', 'ldp') or (request.user.role == 'gv' and latest.get('nguoi_nop_id') == request.user.pk)
                result.append({'ma_de_thi': key, 'hoc_phan': paper['hoc_phan_id'],
                               'ten_hoc_phan': courses[paper['hoc_phan_id']]['ten_hoc_phan'],
                               'trang_thai': paper['trang_thai'], 'ky_thi': paper['ky_thi_id'],
                               'ten_ky_thi': exam.get('ten_ky_thi'), 'closed': exam.get('trang_thai') == 'DaKetThuc',
                               'version': paper['updated_at'], 'lan_nop': len(submitted),
                               'tham_chieu': latest.get('tep_dinh_kem') if can_read else None,
                               'ghi_chu': review.get('ghi_chu') if paper['trang_thai'] != 'DaNop' else None,
                               'nguoi_duyet': approver.get('full_name') or approver.get('username'), 'ngay_duyet': paper['ngay_duyet']})
            return Response(result, headers={'Cache-Control': 'private, no-store'})
        rows = visible_papers(request.user).select_related('hoc_phan', 'ky_thi', 'nguoi_duyet').prefetch_related(
            'nop_de_thi', 'ra_soat_de_thi').order_by('-created_at')
        result = []
        for paper in rows:
            submissions = list(paper.nop_de_thi.all())
            latest = max(submissions, key=lambda item: item.pk, default=None)
            review = max(paper.ra_soat_de_thi.all(), key=lambda item: item.pk, default=None)
            can_read = request.user.role in ('dvcm', 'ldp') or (
                latest and request.user.role == 'gv' and latest.nguoi_nop_id == request.user.pk)
            result.append({
                'ma_de_thi': paper.pk, 'hoc_phan': paper.hoc_phan_id,
                'ten_hoc_phan': paper.hoc_phan.ten_hoc_phan, 'trang_thai': paper.trang_thai,
                'ky_thi': paper.ky_thi_id, 'ten_ky_thi': paper.ky_thi.ten_ky_thi if paper.ky_thi_id else None,
                'closed': bool(paper.ky_thi_id and paper.ky_thi.trang_thai == 'DaKetThuc'),
                'version': paper.updated_at.isoformat(), 'lan_nop': len(submissions),
                'tham_chieu': latest.tep_dinh_kem if latest and can_read else None,
                'ghi_chu': review.ghi_chu if review and paper.trang_thai != 'DaNop' else None,
                'nguoi_duyet': (paper.nguoi_duyet.full_name or paper.nguoi_duyet.username) if paper.nguoi_duyet else None,
                'ngay_duyet': paper.ngay_duyet,
            })
        return Response(result, headers={'Cache-Control': 'private, no-store'})

    @transaction.atomic
    def post(self, request):
        if request.user.role not in ('dvcm', 'gv'):
            return Response({'error': 'Chỉ GV/ĐVCM được tạo hồ sơ đề thi.'}, status=403)
        course = exam_courses(request.user).filter(pk=request.data.get('hoc_phan')).first()
        if not course:
            return Response({'error': 'Học phần không thuộc phạm vi phụ trách.'}, status=400)
        key = record_code(request.data.get('ma_de_thi'))
        exam = paper_exam(request.data.get('ky_thi'), course, request.user) if 'ky_thi' in request.data else None

        def _apply():
            paper, created = DeThi.objects.get_or_create(pk=key, defaults={
                'hoc_phan': course, 'ky_thi': exam, 'nguoi_tao': request.user})
            if not created:
                return Response({'error': 'Mã đề thi đã tồn tại.'}, status=409)
            AuditLog.objects.create(actor=request.user, action=f'Tạo đề {key}, kỳ {paper.ky_thi_id or "chưa gắn"}')
            return Response({'ma_de_thi': key, 'trang_thai': paper.trang_thai, 'ky_thi': paper.ky_thi_id}, status=201)

        if settings.FIREBASE_NATIVE_PAPERS:
            from .views_common import apply_native_plan
            _, res = apply_native_plan(
                'paper_create',
                request.user,
                tracked=[(DeThi, {'pk': key})],
                execute=_apply,
            )
            return res
        return _apply()


class DeThiWorkflowAPI(RoleAPIView):
    required_roles = ('tkt', 'dvcm', 'gv', 'ldp')

    @transaction.atomic
    def post(self, request, pk):
        de = visible_papers(request.user).select_for_update().filter(pk=pk).first()
        if not de:
            return Response({'error': 'Không tìm thấy đề thi.'}, status=status.HTTP_404_NOT_FOUND)
        action = request.data.get('action')
        def _apply():
            cur = visible_papers(request.user).select_for_update().get(pk=de.pk)
            if 'version' in request.data and request.data['version'] != cur.updated_at.isoformat():
                return Response({'error': 'Hồ sơ đã thay đổi. Hãy tải lại trước khi xử lý.'}, status=409)
            if action == 'link_exam':
                if request.user.role != 'dvcm':
                    return Response({'error': 'Chỉ ĐVCM được gắn kỳ cho hồ sơ cũ.'}, status=403)
                if cur.ky_thi_id:
                    return Response({'error': 'Hồ sơ đã được gắn kỳ thi.'}, status=409)
                cur.ky_thi = paper_exam(request.data.get('ky_thi'), cur.hoc_phan, request.user)
            elif action == 'submit':
                if request.user.role not in ('gv', 'dvcm') or cur.trang_thai not in ('MoiTao', 'CanChinhSua'):
                    return Response({'error': 'Không thể nộp đề ở trạng thái hiện tại.'}, status=status.HTTP_409_CONFLICT)
                ref = request.data.get('tep_dinh_kem')
                ref = ref.strip() if isinstance(ref, str) else ''
                if not ref or len(ref)>255:
                    return Response({'error': 'Cần mã tham chiếu hồ sơ đề thi, tối đa 255 ký tự.'}, status=400)
                NopDeThi.objects.create(de_thi=cur, nguoi_nop=request.user, tep_dinh_kem=ref)
                cur.trang_thai = 'DaNop'
            elif action == 'review':
                if request.user.role not in ('dvcm', 'ldp') or cur.trang_thai != 'DaNop':
                    return Response({'error': 'Không thể rà soát đề ở trạng thái hiện tại.'}, status=status.HTTP_409_CONFLICT)
                ket_qua = request.data.get('ket_qua')
                if ket_qua not in ('Dat', 'KhongDat'):
                    return Response({'error': 'ket_qua phải là Dat hoặc KhongDat.'}, status=status.HTTP_400_BAD_REQUEST)
                note = request.data.get('ghi_chu') or ''
                if not isinstance(note, str) or (ket_qua == 'KhongDat' and not note.strip()):
                    return Response({'error': 'Cần ghi rõ nội dung đề nghị chỉnh sửa.'}, status=400)
                RaSoatDeThi.objects.create(de_thi=cur, nguoi_rao_soat=request.user, ket_qua=ket_qua, ghi_chu=note.strip())
                cur.trang_thai = 'DaRaSoat' if ket_qua == 'Dat' else 'CanChinhSua'
            elif action == 'approve':
                if request.user.role != 'dvcm' or cur.trang_thai != 'DaRaSoat':
                    return Response({'error': 'Chỉ ĐVCM được duyệt đề đã rà soát đạt.'}, status=status.HTTP_403_FORBIDDEN)
                cur.trang_thai = 'DaDuyet'
                cur.nguoi_duyet = request.user
                cur.ngay_duyet = timezone.now()
            else:
                return Response({'error': 'Action không được hỗ trợ.'}, status=status.HTTP_400_BAD_REQUEST)
            cur.save(update_fields=['trang_thai', 'ky_thi', 'nguoi_duyet', 'ngay_duyet', 'updated_at'])
            AuditLog.objects.create(actor=request.user, action=f'{action} đề thi {pk}, kỳ {cur.ky_thi_id or "chưa gắn"}')
            return Response({'status': 'success', 'ma_de_thi': pk, 'trang_thai': cur.trang_thai})

        if settings.FIREBASE_NATIVE_PAPERS:
            from .views_common import apply_native_plan
            _, res = apply_native_plan(
                f'paper_{action or "workflow"}',
                request.user,
                tracked=[(DeThi, {'pk': de.pk}), (NopDeThi, {'de_thi_id': de.pk}), (RaSoatDeThi, {'de_thi_id': de.pk})],
                execute=_apply,
            )
            return res
        return _apply()


class DotInSaoAPI(RoleAPIView):
    required_roles = ('tkt',)

    def get(self, request):
        if settings.FIREBASE_READS:
            batches = FirestoreRepository(DotInSao).list()
            entries = FirestoreRepository(NhatKyInSao).list()
            users = {row['_source_pk']: row for row in FirestoreRepository(User).list()}
            printed = {}
            for row in entries:
                key = row['dot_in_sao_id']
                printed[key] = printed.get(key, 0) + row['so_ban_in']
            return Response({
                'batches': [{**{key: row[key] for key in ('ma_dot_in_sao', 'de_thi_id', 'so_luong_ban_in', 'trang_thai')},
                             'printed': printed.get(row['_source_pk'], 0)} for row in sorted(batches, key=lambda item: item['thoi_gian'], reverse=True)],
                'logs': [{**{key: row[key] for key in ('dot_in_sao_id', 'thoi_gian', 'so_ban_in', 'ghi_chu')},
                          'nguoi_thuc_hien__username': users[row['nguoi_thuc_hien_id']]['username'],
                          'nguoi_giam_sat__username': users[row['nguoi_giam_sat_id']]['username']}
                         for row in sorted(entries, key=lambda item: (item['thoi_gian'], item['_source_pk']), reverse=True)],
                'supervisors': [{key: row[key] for key in ('id', 'username', 'full_name')} for row in users.values()
                                if row['is_active'] and row['role'] in ('tkt', 'ldp', 'dvcm', 'gv', 'tkct', 'cvht') and row['_source_pk'] != request.user.pk],
            })
        return Response({
            'batches': list(DotInSao.objects.annotate(printed=Sum('nhat_ky__so_ban_in', default=0)).order_by('-thoi_gian').values(
                'ma_dot_in_sao','de_thi_id','so_luong_ban_in','printed','trang_thai')),
            'logs': list(NhatKyInSao.objects.order_by('-thoi_gian', '-pk').values(
                'dot_in_sao_id', 'thoi_gian', 'nguoi_thuc_hien__username', 'nguoi_giam_sat__username',
                'so_ban_in', 'ghi_chu')),
            'supervisors': list(User.objects.filter(is_active=True,role__in=('tkt','ldp','dvcm','gv','tkct','cvht'))
                                .exclude(pk=request.user.pk).values('id','username','full_name')),
        })

    @transaction.atomic
    def post(self, request):
        de = DeThi.objects.select_for_update().filter(pk=request.data.get('de_thi'), trang_thai='DaDuyet').first()
        if not de:
            return Response({'error': 'Đề thi phải được ĐVCM duyệt trước khi in sao.'}, status=status.HTTP_409_CONFLICT)
        count = positive_quantity(request.data.get('so_luong_ban_in'))
        ma_dot = record_code(request.data.get('ma_dot_in_sao', f'IN-{timezone.now():%Y%m%d%H%M%S%f}'))

        def _apply():
            dot, created = DotInSao.objects.get_or_create(pk=ma_dot, defaults={
                'de_thi': de, 'thoi_gian': timezone.now(), 'so_luong_ban_in': count, 'trang_thai': 'ChuaIn'})
            if not created:
                return Response({'error': 'Mã đợt in sao đã tồn tại.'}, status=409)
            AuditLog.objects.create(actor=request.user, action=f'Lập đợt {ma_dot} cho đề {de.pk}, {count} bản')
            return Response({'ma_dot_in_sao': dot.pk, 'trang_thai': dot.trang_thai}, status=status.HTTP_201_CREATED)

        if settings.FIREBASE_NATIVE_PAPERS:
            from .views_common import apply_native_plan
            _, res = apply_native_plan(
                'print_batch_create',
                request.user,
                tracked=[(DotInSao, {'pk': ma_dot})],
                extra_checks=[(DeThi, {'pk': de.pk}, ['trang_thai'])],
                execute=_apply,
            )
            return res
        return _apply()


class NhatKyInSaoAPI(RoleAPIView):
    required_roles = ('tkt',)

    @transaction.atomic
    def post(self, request, pk):
        dot = DotInSao.objects.select_for_update().filter(pk=pk).first()
        supervisor_id = str(request.data.get('nguoi_giam_sat') or '')
        supervisor = User.objects.filter(pk=supervisor_id, is_active=True, role__in=('tkt','ldp','dvcm','gv','tkct','cvht')).first() if supervisor_id.isdecimal() and len(supervisor_id) <= 18 else None
        if not dot or not supervisor:
            return Response({'error': 'Thiếu đợt in sao hoặc người giám sát.'}, status=status.HTTP_400_BAD_REQUEST)
        if dot.de_thi.trang_thai != 'DaDuyet':
            return Response({'error': 'Đề thi chưa được duyệt.'}, status=409)
        so_ban = positive_quantity(request.data.get('so_ban_in'))
        note = request.data.get('ghi_chu', '')
        if not isinstance(note, str):
            return Response({'error': 'Ghi chú không hợp lệ.'}, status=400)
        request_id = None
        if 'request_id' in request.data:
            try:
                request_id = uuid.UUID(str(request.data['request_id']))
            except ValueError:
                return Response({'error': 'Mã yêu cầu không hợp lệ.'}, status=400)
        def _apply():
            cur_dot = DotInSao.objects.select_for_update().get(pk=dot.pk)
            if request_id:
                prior = NhatKyInSao.objects.filter(request_id=request_id).first()
                if prior:
                    if (prior.dot_in_sao_id, prior.nguoi_thuc_hien_id, prior.nguoi_giam_sat_id,
                            prior.so_ban_in, prior.ghi_chu) != (pk, request.user.pk, supervisor.pk, so_ban, note.strip()):
                        return Response({'error': 'Mã yêu cầu đã dùng cho lần in khác.'}, status=409)
                    return Response({'status': 'success', 'trang_thai': cur_dot.trang_thai, 'replayed': True})
            if cur_dot.trang_thai not in ('ChuaIn', 'DangIn'):
                return Response({'error': 'Đợt in đã đóng hoặc không hợp lệ.'}, status=409)
            da_in = cur_dot.nhat_ky.aggregate(total=Sum('so_ban_in')).get('total') or 0
            if da_in + so_ban > cur_dot.so_luong_ban_in:
                return Response({'error': f'Số bản in lũy kế vượt kế hoạch ({cur_dot.so_luong_ban_in} bản).'}, status=status.HTTP_409_CONFLICT)
            if supervisor.pk == request.user.pk:
                return Response({'error': 'Người thực hiện và người giám sát phải là hai người khác nhau.'}, status=status.HTTP_400_BAD_REQUEST)
            log = dict(dot_in_sao=cur_dot, nguoi_thuc_hien=request.user, nguoi_giam_sat=supervisor,
                       so_ban_in=so_ban, ghi_chu=note.strip())
            if request_id:
                _, created = NhatKyInSao.objects.get_or_create(request_id=request_id, defaults=log)
                if not created:
                    return Response({'error': 'Yêu cầu đã xử lý. Hãy tải lại nhật ký.'}, status=409)
            else:
                NhatKyInSao.objects.create(**log)
            AuditLog.objects.create(actor=request.user, action=f'Ghi nhật ký {pk}, {so_ban} bản, giám sát {supervisor.pk}')
            da_in += so_ban
            cur_dot.trang_thai = 'DaIn' if da_in == cur_dot.so_luong_ban_in else 'DangIn'
            cur_dot.save(update_fields=['trang_thai', 'updated_at'])
            return Response({'status': 'success', 'trang_thai': cur_dot.trang_thai})

        if settings.FIREBASE_NATIVE_PAPERS:
            from .views_common import apply_native_plan
            _, res = apply_native_plan(
                'print_log_create',
                request.user,
                tracked=[(DotInSao, {'pk': dot.pk}), (NhatKyInSao, {'dot_in_sao_id': dot.pk})],
                extra_checks=[(DeThi, {'pk': dot.de_thi_id}, ['trang_thai'])],
                execute=_apply,
            )
            return res
        return _apply()

