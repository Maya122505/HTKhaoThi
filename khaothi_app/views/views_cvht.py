from django.shortcuts import render
from django.conf import settings
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework import status
from ..models import (PhienBanCotDiem, CauHinhPhucKhao, CauHinhThoiGianDotThi, CauHinhHeThong, AuditLog, KyThi,
                      HocPhan, CauHinhDiemHocPhan, DiemThanhPhan, SinhVien, BangDiemHocPhan, User,
                      NgayNghiLe, HoSoVangThi, DanhSachThiSinh)
from ..serializers import PhienBanCotDiemSerializer, CauHinhPhucKhaoSerializer
from django.utils.dateparse import parse_datetime, parse_date
from django.utils import timezone
from django.db import transaction
from .views_common import ensure_actor_logged_in, RoleAPIView
from ..services.regulation_codes import normalize_regulation_code
from ..services.firestore_repository import FirestoreRepository
from ..services.absence_deadlines import get_absence_policy, absence_submission_deadline
from django.core.exceptions import ValidationError
from django.core.validators import URLValidator

def cvht_view(request):
    """
    Chuyên viên Hệ thống (CVHT) Portal view.
    """
    ensure_actor_logged_in(request, 'cvht')
    return render(request, 'khaothi_app/cvht/giaodienCVHT.html')

class PhienBanCotDiemAPI(RoleAPIView):
    required_roles = ('cvht',)
    """
    API để quản lý Phiên bản Cột điểm.
    """
    def get(self, request, *args, **kwargs):
        if getattr(settings, 'FIREBASE_READS', False):
            rows = FirestoreRepository(PhienBanCotDiem).list()
            courses = FirestoreRepository(HocPhan).get_many(row.get('ma_hoc_phan_id') for row in rows)
            return Response([{
                'ma_phien_ban': row.get('_source_pk'),
                'ten_phien_ban': row.get('ten_phien_ban'),
                'thoi_gian_ap_dung': row.get('thoi_gian_ap_dung'),
                'thoi_gian_ket_thuc': row.get('thoi_gian_ket_thuc'),
                'thoi_gian_cong_bo': row.get('thoi_gian_cong_bo'),
                'trang_thai': row.get('trang_thai'),
                'ma_hoc_phan': courses.get(row.get('ma_hoc_phan_id'), {}).get('ten_hoc_phan'),
            } for row in rows])
        configs = PhienBanCotDiem.objects.all()
        serializer = PhienBanCotDiemSerializer(configs, many=True)
        return Response(serializer.data)

    @transaction.atomic
    def post(self, request, *args, **kwargs):
        # Sử dụng update_or_create để vừa tạo mới vừa cập nhật
        serializer = PhienBanCotDiemSerializer(data=request.data)
        if serializer.is_valid():
            validated_data = serializer.validated_data
            key = validated_data.get('ma_phien_ban')

            def _apply():
                instance, created = PhienBanCotDiem.objects.update_or_create(
                    ma_phien_ban=key,
                    defaults=validated_data
                )
                return Response(PhienBanCotDiemSerializer(instance).data, status=status.HTTP_200_OK if not created else status.HTTP_201_CREATED)

            if settings.FIREBASE_NATIVE_CONFIG:
                from .views_common import apply_native_plan
                _, res = apply_native_plan(
                    'grade_version_config',
                    request.user,
                    tracked=[(PhienBanCotDiem, {'pk': key})],
                    execute=_apply,
                )
                return res
            return _apply()
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

class CauHinhPhucKhaoAPI(RoleAPIView):
    required_roles = ('cvht',)
    """
    API để quản lý Cấu hình Phúc khảo.
    """
    def get(self, request, *args, **kwargs):
        if getattr(settings, 'FIREBASE_READS', False):
            rows = FirestoreRepository(CauHinhPhucKhao).list()
            courses = FirestoreRepository(HocPhan).get_many(row.get('ma_hoc_phan_id') for row in rows)
            return Response([{
                'ma_cau_hinh': row.get('_source_pk'),
                'thoi_gian_mo_cong': row.get('thoi_gian_mo_cong'),
                'thoi_gian_khoa_cong': row.get('thoi_gian_khoa_cong'),
                'han_chot_cham': row.get('han_chot_cham'),
                'trang_thai': row.get('trang_thai'),
                'ma_hoc_phan': courses.get(row.get('ma_hoc_phan_id'), {}).get('ten_hoc_phan'),
            } for row in rows])
        configs = CauHinhPhucKhao.objects.all()
        serializer = CauHinhPhucKhaoSerializer(configs, many=True)
        return Response(serializer.data)

    @transaction.atomic
    def post(self, request, *args, **kwargs):
        serializer = CauHinhPhucKhaoSerializer(data=request.data)
        if serializer.is_valid():
            validated_data = serializer.validated_data
            key = validated_data.get('ma_cau_hinh')

            def _apply():
                instance, created = CauHinhPhucKhao.objects.update_or_create(
                    ma_cau_hinh=key,
                    defaults=validated_data
                )
                return Response(CauHinhPhucKhaoSerializer(instance).data, status=status.HTTP_200_OK if not created else status.HTTP_201_CREATED)

            if settings.FIREBASE_NATIVE_CONFIG:
                from .views_common import apply_native_plan
                _, res = apply_native_plan(
                    'appeal_config',
                    request.user,
                    tracked=[(CauHinhPhucKhao, {'pk': key})],
                    execute=_apply,
                )
                return res
            return _apply()
        return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

class SystemConfigAPI(RoleAPIView):
    required_roles = ('cvht',)

    @transaction.atomic
    def post(self, request, *args, **kwargs):
        system_configs_data = request.data.get('systemConfigsData', {})
        system_globals = request.data.get('systemGlobals', {})
        if not isinstance(system_configs_data, dict) or not isinstance(system_globals, dict):
            return Response({'error': 'Cấu trúc cấu hình không hợp lệ.'}, status=status.HTTP_400_BAD_REQUEST)
        if any(not isinstance(key, str) or not key or len(key) > 100 for key in system_globals):
            return Response({'error': 'Tên cấu hình hệ thống không hợp lệ.'}, status=status.HTTP_400_BAD_REQUEST)

        date_fields = {
            'nhapDiem': {
                'start': 'tg_bat_dau_nhap', 'end': 'tg_khoa_cong_nhap', 'publish': 'tg_cong_bo_diem',
                'nop_de': 'tg_nop_de_thi', 'nhap_tp': 'tg_nhap_diem_tp', 'trong_so': 'tg_cau_hinh_trong_so',
                'dieu_kien': 'tg_chot_dieu_kien_thi', 'quy_doi': 'tg_chot_quy_doi',
            },
            'phucKhao': {
                'start': 'tg_mo_nhan_don_pk', 'end': 'tg_khoa_nhan_don_pk', 'deadline': 'han_chot_cham_pk',
            },
        }
        prepared = []
        for group, fields in date_fields.items():
            values = system_configs_data.get(group, {})
            if not isinstance(values, dict):
                return Response({'error': f'Cấu hình {group} không hợp lệ.'}, status=status.HTTP_400_BAD_REQUEST)
            for key, item_settings in values.items():
                if not isinstance(key, str) or len(key.split('_')) < 3 or not isinstance(item_settings, dict):
                    return Response({'error': f'Mã đợt thi hoặc cấu hình {group} không hợp lệ.'}, status=status.HTTP_400_BAD_REQUEST)
                if not item_settings or set(item_settings) - fields.keys():
                    return Response({'error': 'Thiếu mốc hoặc tên mốc không hợp lệ.'}, status=400)
                year, semester, period = key.split('_', 2)
                if not all((year, semester, period)) or len(period) > 20 or not KyThi.objects.filter(
                    nam_hoc=year, hoc_ky=semester, dot_thi=period
                ).exists():
                    return Response({'error': 'Vui lòng chọn đúng năm học, học kỳ và đợt thi đã tạo (tên đợt tối đa 20 ký tự).'}, status=400)
                normalized = {}
                for input_name, model_name in fields.items():
                    if input_name not in item_settings:
                        continue
                    raw_value = item_settings.get(input_name, '')
                    if raw_value in (None, ''):
                        normalized[model_name] = None
                        continue
                    if not isinstance(raw_value, str):
                        return Response({'error': f'Mốc thời gian {input_name} phải là chuỗi ngày giờ.'}, status=status.HTTP_400_BAD_REQUEST)
                    try:
                        parsed = parse_datetime(raw_value)
                    except (ValueError, OverflowError):
                        parsed = None
                    if parsed is None:
                        return Response({'error': f'Mốc thời gian {input_name} không hợp lệ.'}, status=status.HTTP_400_BAD_REQUEST)
                    if timezone.is_naive(parsed):
                        parsed = timezone.make_aware(parsed, timezone.get_current_timezone())
                    normalized[model_name] = parsed
                if group == 'nhapDiem' and item_settings.keys().isdisjoint({'start', 'end', 'publish'}):
                    if any(value is None for value in normalized.values()):
                        return Response({'error': 'Cần nhập ngày giờ cho mốc đã chọn.'}, status=400)
                elif group == 'nhapDiem':
                    start, end, publish = (normalized.get(name) for name in ('tg_bat_dau_nhap', 'tg_khoa_cong_nhap', 'tg_cong_bo_diem'))
                    if not start or not end or not publish or not start < end < publish:
                        return Response({'error': 'Mốc nhập điểm phải đủ và theo thứ tự bắt đầu < khóa cổng < công bố.'}, status=status.HTTP_400_BAD_REQUEST)
                else:
                    start, end, deadline = (normalized.get(name) for name in ('tg_mo_nhan_don_pk', 'tg_khoa_nhan_don_pk', 'han_chot_cham_pk'))
                    if not start or not end or not deadline or start >= end:
                        return Response({'error': 'Mốc phúc khảo phải đủ và thời điểm khóa cổng phải sau thời điểm mở.'}, status=status.HTTP_400_BAD_REQUEST)
                prepared.append((key.split('_', 2), normalized))

        def _apply():
            for key, value in system_globals.items():
                CauHinhHeThong.objects.update_or_create(
                    key=key,
                    defaults={'value': str(value), 'nguoi_cap_nhat': request.user}
                )

            for parts, normalized in prepared:
                nam_hoc, hoc_ky, dot_thi = parts
                ch_obj, _ = CauHinhThoiGianDotThi.objects.select_for_update().get_or_create(
                    nam_hoc=nam_hoc, hoc_ky=hoc_ky, dot_thi=dot_thi,
                )
                for field_name, value in normalized.items():
                    setattr(ch_obj, field_name, value)
                ch_obj.is_locked = True
                ch_obj.save()

            AuditLog.objects.create(actor=request.user, action=f'Cập nhật cấu hình hệ thống: {len(system_globals)} biến toàn cục, {len(prepared)} nhóm mốc thời gian')
            return Response({'status': 'success', 'message': 'Cập nhật cấu hình thành công'}, status=status.HTTP_200_OK)

        if settings.FIREBASE_NATIVE_CONFIG:
            from .views_common import apply_native_plan
            tracked = [(CauHinhHeThong, {'pk': key}) for key in system_globals]
            seen_scopes = set()
            for parts, _ in prepared:
                scope_key = tuple(parts)
                if scope_key not in seen_scopes:
                    seen_scopes.add(scope_key)
                    tracked.append((CauHinhThoiGianDotThi, {'nam_hoc': parts[0], 'hoc_ky': parts[1], 'dot_thi': parts[2]}))
            _, res = apply_native_plan(
                'system_config_update',
                request.user,
                tracked=tracked,
                execute=_apply,
            )
            return res
        return _apply()


class CauHinhVangThiAPI(RoleAPIView):
    required_roles = ('cvht',)

    def get(self, request):
        if getattr(settings, 'FIREBASE_READS', False):
            globals_rows = FirestoreRepository(CauHinhHeThong).get_many(
                ['absence_prenotice_calendar_days', 'absence_submission_workdays'])
            def config_value(key, default):
                row = globals_rows.get(key, {})
                value = row.get('value', default)
                try:
                    return int(value)
                except (TypeError, ValueError):
                    return default
            holidays = [{
                'id': row.get('_source_pk'), 'ngay': row.get('ngay'),
                'ten_ngay_nghi': row.get('ten_ngay_nghi'), 'can_cu': row.get('can_cu'),
                'ghi_chu': row.get('ghi_chu'),
            } for row in FirestoreRepository(NgayNghiLe).list()]
            pending = FirestoreRepository(HoSoVangThi).list(
                filters={'trang_thai': 'ChoDuyet', 'hinh_thuc_nop': 'DotXuat'})
            rosters = FirestoreRepository(DanhSachThiSinh).get_many(
                row.get('danh_sach_thi_sinh_id') for row in pending)
            students = FirestoreRepository(SinhVien).get_many(
                roster.get('sinh_vien_id') for roster in rosters.values())
            waiting = []
            for row in pending:
                roster = rosters.get(row.get('danh_sach_thi_sinh_id'), {})
                student = students.get(roster.get('sinh_vien_id'), {})
                waiting.append({
                    'id': row.get('_source_pk'), 'ma_sinh_vien': roster.get('sinh_vien_id'),
                    'ho_ten': student.get('ho_ten'), 'ma_lich_thi': roster.get('lich_thi_id'),
                    'han_nop_ho_so': row.get('han_nop_ho_so') or '',
                    'da_dieu_chinh': row.get('han_nop_ho_so_dieu_chinh', False),
                    'ly_do_dieu_chinh': row.get('ly_do_dieu_chinh_han', ''),
                })
            result = Response({
                'before_calendardays': config_value('absence_prenotice_calendar_days', 3),
                'after_workdays': config_value('absence_submission_workdays', 3),
                'holidays': sorted(holidays, key=lambda item: item.get('ngay') or ''),
                'ho_so_cho_dieu_chinh': sorted(waiting, key=lambda item: item.get('id') or 0, reverse=True),
            })
            result['Cache-Control'] = 'private, no-store'
            return result
        policy = get_absence_policy()
        response = Response({
            'before_calendardays': policy['before_calendardays'],
            'after_workdays': policy['after_workdays'],
            'holidays': [{
                'id': item.pk, 'ngay': item.ngay.isoformat(), 'ten_ngay_nghi': item.ten_ngay_nghi,
                'can_cu': item.can_cu, 'ghi_chu': item.ghi_chu,
            } for item in NgayNghiLe.objects.order_by('ngay')],
            'ho_so_cho_dieu_chinh': [{
                'id': item.pk, 'ma_sinh_vien': item.danh_sach_thi_sinh.sinh_vien_id,
                'ho_ten': item.danh_sach_thi_sinh.sinh_vien.ho_ten,
                'ma_lich_thi': item.danh_sach_thi_sinh.lich_thi_id,
                'han_nop_ho_so': item.han_nop_ho_so.isoformat() if item.han_nop_ho_so else '',
                'da_dieu_chinh': item.han_nop_ho_so_dieu_chinh,
                'ly_do_dieu_chinh': item.ly_do_dieu_chinh_han,
            } for item in HoSoVangThi.objects.filter(trang_thai='ChoDuyet', hinh_thuc_nop='DotXuat').select_related(
                'danh_sach_thi_sinh__sinh_vien'
            ).order_by('-ngay_tao')],
        })
        response['Cache-Control'] = 'private, no-store'
        return response

    @transaction.atomic
    def post(self, request):
        try:
            before_days = int(request.data.get('before_calendardays'))
            after_days = int(request.data.get('after_workdays'))
        except (TypeError, ValueError):
            return Response({'error': 'Số ngày phải là số nguyên.'}, status=status.HTTP_400_BAD_REQUEST)
        if not 1 <= before_days <= 30 or not 1 <= after_days <= 30:
            return Response({'error': 'Mỗi mốc phải nằm trong khoảng 1 đến 30 ngày.'}, status=status.HTTP_400_BAD_REQUEST)
        old_policy = get_absence_policy()
        values = {
            'absence_prenotice_calendar_days': before_days,
            'absence_submission_workdays': after_days,
        }

        def _apply():
            for key, value in values.items():
                CauHinhHeThong.objects.update_or_create(
                    key=key, defaults={'value': str(value), 'nguoi_cap_nhat': request.user}
                )
            AuditLog.objects.create(actor=request.user, action=(
                'Điều chỉnh chính sách hạn hồ sơ vắng thi: '
                f'trước ngày thi {old_policy["before_calendardays"]}->{before_days} ngày lịch; '
                f'sau ngày thi {old_policy["after_workdays"]}->{after_days} ngày làm việc'
            ))
            return Response({'status': 'success', **get_absence_policy()})

        if settings.FIREBASE_NATIVE_CONFIG:
            from .views_common import apply_native_plan
            _, res = apply_native_plan(
                'absence_policy_update',
                request.user,
                tracked=[(CauHinhHeThong, {'pk': key}) for key in values],
                execute=_apply,
            )
            return res
        return _apply()


class NgayNghiLeConfigAPI(RoleAPIView):
    required_roles = ('cvht',)

    def get(self, request):
        if getattr(settings, 'FIREBASE_READS', False):
            rows = FirestoreRepository(NgayNghiLe).list()
            return Response(sorted([{
                'id': row.get('_source_pk'), 'ngay': row.get('ngay'),
                'ten_ngay_nghi': row.get('ten_ngay_nghi'), 'can_cu': row.get('can_cu'),
                'ghi_chu': row.get('ghi_chu'),
            } for row in rows], key=lambda item: item.get('ngay') or ''))
        return Response([{
            'id': item.pk, 'ngay': item.ngay.isoformat(), 'ten_ngay_nghi': item.ten_ngay_nghi,
            'can_cu': item.can_cu, 'ghi_chu': item.ghi_chu,
        } for item in NgayNghiLe.objects.order_by('ngay')])

    @transaction.atomic
    def post(self, request):
        holiday_date = parse_date(str(request.data.get('ngay') or ''))
        name = str(request.data.get('ten_ngay_nghi') or '').strip()
        source = str(request.data.get('can_cu') or '').strip()
        note = str(request.data.get('ghi_chu') or '').strip()
        if not holiday_date or not name or len(name) > 255:
            return Response({'error': 'Ngày nghỉ hợp lệ và tên ngày nghỉ là bắt buộc.'}, status=status.HTTP_400_BAD_REQUEST)
        if len(source) > 500:
            return Response({'error': 'URL căn cứ tối đa 500 ký tự.'}, status=status.HTTP_400_BAD_REQUEST)
        if not source:
            return Response({'error': 'Cần nhập URL căn cứ chính thức cho ngày nghỉ.'}, status=status.HTTP_400_BAD_REQUEST)
        try:
            URLValidator()(source)
        except ValidationError:
            return Response({'error': 'Đường dẫn căn cứ phải là URL hợp lệ.'}, status=status.HTTP_400_BAD_REQUEST)
        item_id = request.data.get('id')
        item = NgayNghiLe.objects.filter(pk=item_id).first() if item_id else NgayNghiLe.objects.filter(ngay=holiday_date).first()
        if item and NgayNghiLe.objects.exclude(pk=item.pk).filter(ngay=holiday_date).exists():
            return Response({'error': 'Ngày nghỉ này đã tồn tại.'}, status=status.HTTP_409_CONFLICT)
        def _apply():
            cur = NgayNghiLe.objects.filter(pk=item.pk).first() if item else None
            if cur:
                action = (f'Cập nhật ngày nghỉ {cur.ngay}/{cur.ten_ngay_nghi} '
                          f'-> {holiday_date}/{name}; căn cứ mới={source}')
                cur.ngay, cur.ten_ngay_nghi, cur.can_cu, cur.ghi_chu = holiday_date, name, source, note
                cur.save()
                saved = cur
            else:
                saved = NgayNghiLe.objects.create(ngay=holiday_date, ten_ngay_nghi=name, can_cu=source, ghi_chu=note)
                action = f'Thêm ngày nghỉ {holiday_date} ({name})'
            AuditLog.objects.create(actor=request.user, action=action)
            return Response({'id': saved.pk, 'ngay': saved.ngay.isoformat()}, status=status.HTTP_200_OK)

        if settings.FIREBASE_NATIVE_CONFIG:
            from .views_common import apply_native_plan
            _, res = apply_native_plan(
                'holiday_upsert',
                request.user,
                tracked=[(NgayNghiLe, {})],
                execute=_apply,
            )
            return res
        return _apply()

    @transaction.atomic
    def delete(self, request):
        item = NgayNghiLe.objects.filter(pk=request.data.get('id')).first()
        if not item:
            return Response({'error': 'Không tìm thấy ngày nghỉ.'}, status=status.HTTP_404_NOT_FOUND)

        def _apply():
            cur = NgayNghiLe.objects.get(pk=item.pk)
            action = f'Xóa ngày nghỉ {cur.ngay} ({cur.ten_ngay_nghi})'
            cur.delete()
            AuditLog.objects.create(actor=request.user, action=action)
            return Response({'status': 'deleted'})

        if settings.FIREBASE_NATIVE_CONFIG:
            from .views_common import apply_native_plan
            _, res = apply_native_plan(
                'holiday_delete',
                request.user,
                tracked=[(NgayNghiLe, {'pk': item.pk})],
                execute=_apply,
                allow_delete=True,
            )
            return res
        return _apply()


class DieuChinhHanHoSoVangThiAPI(RoleAPIView):
    required_roles = ('cvht',)

    @transaction.atomic
    def post(self, request, pk):
        item = HoSoVangThi.objects.select_for_update().select_related('danh_sach_thi_sinh__lich_thi').filter(pk=pk).first()
        if not item:
            return Response({'error': 'Không tìm thấy hồ sơ.'}, status=status.HTTP_404_NOT_FOUND)
        if item.trang_thai != 'ChoDuyet' or item.hinh_thuc_nop != 'DotXuat':
            return Response({'error': 'Chỉ điều chỉnh hạn của hồ sơ đột xuất đang chờ xét.'}, status=status.HTTP_409_CONFLICT)
        note = str(request.data.get('ly_do') or '').strip()
        if not note:
            return Response({'error': 'Bắt buộc ghi lý do điều chỉnh hạn.'}, status=status.HTTP_400_BAD_REQUEST)
        raw_date = str(request.data.get('han_nop_ho_so') or '').strip()
        revised_date = parse_date(raw_date) if raw_date else absence_submission_deadline(item.danh_sach_thi_sinh.lich_thi.ngay_thi)
        if not revised_date:
            return Response({'error': 'Ngày hạn mới không hợp lệ.'}, status=status.HTTP_400_BAD_REQUEST)
        if revised_date < item.danh_sach_thi_sinh.lich_thi.ngay_thi:
            return Response({'error': 'Hạn nộp không thể trước ngày thi.'}, status=status.HTTP_400_BAD_REQUEST)
        def _apply():
            cur = HoSoVangThi.objects.select_for_update().get(pk=item.pk)
            old_date = cur.han_nop_ho_so
            cur.han_nop_ho_so = revised_date
            cur.han_nop_ho_so_dieu_chinh = bool(raw_date)
            cur.ly_do_dieu_chinh_han = note if raw_date else ''
            cur.save(update_fields=['han_nop_ho_so', 'han_nop_ho_so_dieu_chinh', 'ly_do_dieu_chinh_han'])
            AuditLog.objects.create(actor=request.user, action=(
                f'Điều chỉnh hạn hồ sơ vắng thi {cur.pk}: {old_date}->{revised_date}; '
                f'điều chỉnh thủ công={bool(raw_date)}; lý do={note}'
            ))
            return Response({
                'id': cur.pk, 'han_nop_ho_so': revised_date.isoformat(),
                'da_dieu_chinh': cur.han_nop_ho_so_dieu_chinh,
                'ly_do_dieu_chinh': cur.ly_do_dieu_chinh_han,
            })

        if settings.FIREBASE_NATIVE_CONFIG:
            from .views_common import apply_native_plan
            _, res = apply_native_plan(
                'absence_deadline_adjust',
                request.user,
                tracked=[(HoSoVangThi, {'pk': item.pk})],
                execute=_apply,
            )
            return res
        return _apply()


class CauHinhDanhGiaHocPhanAPI(RoleAPIView):
    """Cấu hình cột đánh giá theo đề cương; TT56 được kiểm soát khi chọn rõ căn cứ."""
    required_roles = ('cvht',)

    def get(self, request):
        hoc_phan_id = request.query_params.get('hoc_phan')
        if getattr(settings, 'FIREBASE_READS', False):
            course_rows = FirestoreRepository(HocPhan).list()
            courses = [{
                'id': row.get('_source_pk'), 'ma_hoc_phan': row.get('_source_pk'),
                'ten_hoc_phan': row.get('ten_hoc_phan'), 'so_tin_chi': row.get('so_tin_chi'),
            } for row in course_rows]
            rule = request.query_params.get('ma_quy_che_dao_tao')
            configs = []
            for row in FirestoreRepository(CauHinhDiemHocPhan).list(
                filters={'hoc_phan_id': hoc_phan_id} if hoc_phan_id else None
            ):
                if rule is not None and normalize_regulation_code(row.get('ma_quy_che_dao_tao')) != normalize_regulation_code(rule):
                    continue
                configs.append({
                    'id': row.get('_source_pk'),
                    'ten_cot_diem': row.get('ten_cot_diem'),
                    'trong_so': row.get('trong_so'),
                    'loai_diem': row.get('loai_diem'),
                    'ma_quy_che_dao_tao': row.get('ma_quy_che_dao_tao'),
                    'danh_gia_tu_xa': row.get('danh_gia_tu_xa'),
                    'hinh_thuc_xep_loai': row.get('hinh_thuc_xep_loai'),
                    'la_do_an_khoa_luan': row.get('la_do_an_khoa_luan'),
                    'thang_diem_toi_da': row.get('thang_diem_toi_da'),
                    'so_chu_so_thap_phan': row.get('so_chu_so_thap_phan'),
                    'thoi_gian_mo_cong': row.get('thoi_gian_mo_cong'),
                    'thoi_gian_khoa_cong': row.get('thoi_gian_khoa_cong'),
                })
            return Response({'hoc_phans': courses, 'cau_hinh': configs})
        courses = [{'id': hp.pk, 'ma_hoc_phan': hp.ma_hoc_phan, 'ten_hoc_phan': hp.ten_hoc_phan,
                    'so_tin_chi': hp.so_tin_chi}
                   for hp in HocPhan.objects.order_by('ten_hoc_phan')]
        configs = []
        if hoc_phan_id:
            config_query = CauHinhDiemHocPhan.objects.filter(hoc_phan_id=hoc_phan_id)
            rows = list(config_query.order_by('id').values(
                'id', 'ten_cot_diem', 'trong_so', 'loai_diem', 'ma_quy_che_dao_tao',
                'danh_gia_tu_xa', 'hinh_thuc_xep_loai', 'la_do_an_khoa_luan',
                'thang_diem_toi_da', 'so_chu_so_thap_phan',
                'thoi_gian_mo_cong', 'thoi_gian_khoa_cong'))
            rule = request.query_params.get('ma_quy_che_dao_tao')
            configs = [row for row in rows if normalize_regulation_code(row['ma_quy_che_dao_tao']) == normalize_regulation_code(rule)] if rule is not None else rows
        return Response({'hoc_phans': courses, 'cau_hinh': configs})

    @transaction.atomic
    def post(self, request):
        from decimal import Decimal, InvalidOperation
        hoc_phan_id = request.data.get('hoc_phan')
        ma_quy_che = normalize_regulation_code(request.data.get('ma_quy_che_dao_tao', ''))
        hinh_thuc_xep_loai = str(request.data.get('hinh_thuc_xep_loai', '')).strip()
        la_do_an = request.data.get('la_do_an_khoa_luan', False)
        rows = request.data.get('cau_hinh')
        hp = HocPhan.objects.select_for_update().filter(pk=hoc_phan_id).first()
        if not hp:
            return Response({'error': 'Không tìm thấy học phần.'}, status=status.HTTP_404_NOT_FOUND)
        if not ma_quy_che or len(ma_quy_che) > 100:
            return Response({'error': 'Cần ghi rõ mã quy chế/căn cứ áp dụng.'}, status=status.HTTP_400_BAD_REQUEST)
        if hinh_thuc_xep_loai not in ('', 'TheoMuc', 'ChiDat'):
            return Response({'error': 'Hình thức xếp loại điểm không hợp lệ.'}, status=status.HTTP_400_BAD_REQUEST)
        if not isinstance(la_do_an, bool):
            return Response({'error': 'Loại học phần/đồ án không hợp lệ.'}, status=status.HTTP_400_BAD_REQUEST)
        if not isinstance(rows, list) or not rows:
            return Response({'error': 'Danh sách cột điểm không được rỗng.'}, status=status.HTTP_400_BAD_REQUEST)
        prepared, names = [], set()
        for row in rows:
            if not isinstance(row, dict):
                return Response({'error': 'Cấu hình cột điểm không hợp lệ.'}, status=status.HTTP_400_BAD_REQUEST)
            name, kind = str(row.get('ten_cot_diem', '')).strip(), row.get('loai_diem')
            if not name or len(name) > 255 or name.casefold() in names or kind not in ('ThanhPhan', 'CuoiKy'):
                return Response({'error': 'Tên cột điểm phải duy nhất và loại điểm hợp lệ.'}, status=status.HTTP_400_BAD_REQUEST)
            names.add(name.casefold())
            try:
                weight = Decimal(str(row.get('trong_so')))
            except (InvalidOperation, TypeError, ValueError):
                return Response({'error': f'Trọng số không hợp lệ ở cột {name}.'}, status=status.HTTP_400_BAD_REQUEST)
            if not weight.is_finite() or weight <= 0 or weight > 100 or weight.as_tuple().exponent < -2:
                return Response({'error': f'Trọng số cột {name} phải lớn hơn 0, không quá 100 và tối đa 2 chữ số thập phân.'}, status=status.HTTP_400_BAD_REQUEST)
            remote = row.get('danh_gia_tu_xa', False)
            if not isinstance(remote, bool):
                return Response({'error': f'Cờ đánh giá từ xa không hợp lệ ở cột {name}.'}, status=status.HTTP_400_BAD_REQUEST)
            try:
                score_max = Decimal(str(row.get('thang_diem_toi_da', '10')))
                score_precision = int(row.get('so_chu_so_thap_phan', 2))
            except (InvalidOperation, TypeError, ValueError):
                return Response({'error': f'Thang điểm hoặc độ chính xác không hợp lệ ở cột {name}.'}, status=status.HTTP_400_BAD_REQUEST)
            if not score_max.is_finite() or score_max <= 0 or score_max > Decimal('9999999.99') or score_max.as_tuple().exponent < -2:
                return Response({'error': f'Điểm tối đa của cột {name} phải lớn hơn 0, tối đa 2 chữ số thập phân.'}, status=status.HTTP_400_BAD_REQUEST)
            if not 0 <= score_precision <= 4:
                return Response({'error': f'Số chữ số thập phân cột {name} phải từ 0 đến 4.'}, status=status.HTTP_400_BAD_REQUEST)
            if kind == 'CuoiKy' and (score_max != Decimal('10') or score_precision > 2):
                return Response({'error': 'Điểm thi cuối kỳ hiện được chấm và lưu theo thang 10, tối đa 2 chữ số thập phân.'}, status=status.HTTP_400_BAD_REQUEST)
            prepared.append((name, weight, kind, remote, score_max, score_precision))
        if sum((row[1] for row in prepared), Decimal('0')) != Decimal('100'):
            return Response({'error': 'Tổng trọng số các cột điểm phải bằng 100%.'}, status=status.HTTP_400_BAD_REQUEST)
        if ma_quy_che == 'TT56/2026':
            if hinh_thuc_xep_loai not in ('TheoMuc', 'ChiDat'):
                return Response({'error': 'Theo TT56/2026, cần chọn loại học phần: xếp loại theo mức hoặc chỉ yêu cầu đạt.'}, status=status.HTTP_400_BAD_REQUEST)
            minimum = 1 if la_do_an else (2 if hp.so_tin_chi < 2 else 3)
            finals = [row for row in prepared if row[2] == 'CuoiKy']
            remote_weight = sum((row[1] for row in prepared if row[3]), Decimal('0'))
            if len(prepared) < minimum:
                return Response({'error': f'Theo TT56/2026, học phần này cần tối thiểu {minimum} điểm đánh giá.'}, status=status.HTTP_400_BAD_REQUEST)
            if len(finals) != 1 or finals[0][1] < Decimal('50'):
                return Response({'error': 'Theo TT56/2026, cần đúng một cột điểm thi cuối kỳ có trọng số tối thiểu 50%.'}, status=status.HTTP_400_BAD_REQUEST)
            if remote_weight > Decimal('50'):
                return Response({'error': 'Theo TT56/2026, tổng trọng số đánh giá từ xa không được vượt quá 50%.'}, status=status.HTTP_400_BAD_REQUEST)
        matching_config_ids = [item.pk for item in CauHinhDiemHocPhan.objects.filter(hoc_phan=hp)
                               if normalize_regulation_code(item.ma_quy_che_dao_tao) == ma_quy_che]
        existing = CauHinhDiemHocPhan.objects.filter(pk__in=matching_config_ids)
        if DiemThanhPhan.objects.filter(cau_hinh__in=existing).exists():
            return Response({'error': 'Đã có điểm thành phần; không thể thay đổi cấu hình để tránh làm sai lệch điểm đã nhập.'}, status=status.HTTP_409_CONFLICT)
        if BangDiemHocPhan.objects.filter(lop_hp__hoc_phan=hp, sinh_vien__ma_quy_che_dao_tao=ma_quy_che).exists():
            return Response({'error': 'Đã có bảng điểm tổng hợp theo quy chế này; không thể thay cấu hình vì snapshot điểm sẽ không còn truy vết được với cấu hình hiện tại.'}, status=status.HTTP_409_CONFLICT)
        def _apply():
            CauHinhDiemHocPhan.objects.filter(pk__in=matching_config_ids).delete()
            CauHinhDiemHocPhan.objects.bulk_create([
                CauHinhDiemHocPhan(hoc_phan=hp, ten_cot_diem=name, trong_so=weight, loai_diem=kind,
                                   ma_quy_che_dao_tao=ma_quy_che, danh_gia_tu_xa=remote,
                                   thang_diem_toi_da=score_max, so_chu_so_thap_phan=score_precision,
                                   hinh_thuc_xep_loai=hinh_thuc_xep_loai, la_do_an_khoa_luan=la_do_an)
                for name, weight, kind, remote, score_max, score_precision in prepared
            ])
            AuditLog.objects.create(actor=request.user, action=f'Cấu hình {len(prepared)} cột đánh giá học phần {hp.pk} theo {ma_quy_che}')
            return Response({'status': 'success', 'count': len(prepared)})

        if settings.FIREBASE_NATIVE_CONFIG:
            from .views_common import apply_native_plan
            _, res = apply_native_plan(
                'course_assessment_config',
                request.user,
                tracked=[(CauHinhDiemHocPhan, {'hoc_phan_id': hp.pk})],
                execute=_apply,
                allow_delete=True,
            )
            return res
        return _apply()


class CapNhatKhoaQuyCheSinhVienAPI(RoleAPIView):
    required_roles = ('cvht',)

    def get(self, request):
        search = request.query_params.get('q', '').strip()
        paged = 'page_size' in request.query_params
        try:
            size = int(request.query_params.get('page_size', 200))
            if not 1 <= size <= 200:
                raise ValueError
        except ValueError:
            return Response({'error': 'Số dòng mỗi trang phải từ 1 đến 200.'}, status=400)
        after = request.query_params.get('after', '')
        fields = ('ho_ten', 'khoa_tuyen_sinh', 'ma_quy_che_dao_tao')
        limit = size + int(paged)
        if getattr(settings, 'FIREBASE_READS', False):
            repo = FirestoreRepository(SinhVien)
            rows = []
            needle = search.casefold()
            # Firestore cannot filter arbitrary substrings. Stop at the first
            # complete page of matches instead of materializing the collection.
            batch = max(100, limit) if search else limit
            while len(rows) < limit:
                chunk = list(repo.by_source_key(after=after, fields=fields, limit=batch))
                for record in chunk:
                    sid = record['_source_pk']
                    if needle and needle not in sid.casefold() and needle not in str(record.get('ho_ten', '')).casefold():
                        continue
                    rows.append({'ma_sinh_vien': sid, **{key: record.get(key) for key in fields}})
                    if len(rows) == limit:
                        break
                if len(chunk) < batch:
                    break
                after = chunk[-1]['_source_pk']
        else:
            from django.db.models import Q
            query = SinhVien.objects.order_by('ma_sinh_vien')
            if after:
                query = query.filter(pk__gt=after)
            if search:
                query = query.filter(Q(ma_sinh_vien__icontains=search) | Q(ho_ten__icontains=search))
            rows = list(query.values('ma_sinh_vien', *fields)[:limit])
        for row in rows:
            row['ma_quy_che_dao_tao'] = row['ma_quy_che_dao_tao'] or ''
        if not paged:
            return Response(rows)
        return Response({'items': rows[:size], 'next': rows[size-1]['ma_sinh_vien'] if len(rows) > size else None})

    @transaction.atomic
    def post(self, request):
        rows = request.data.get('sinh_vien')
        if not isinstance(rows, list) or not rows:
            return Response({'error': 'Danh sách sinh viên không hợp lệ.'}, status=status.HTTP_400_BAD_REQUEST)
        ids = [str(row.get('ma_sinh_vien', '')).strip() for row in rows if isinstance(row, dict)]
        if len(ids) != len(rows) or any(not value for value in ids) or len(set(ids)) != len(ids):
            return Response({'error': 'Mã sinh viên thiếu hoặc bị lặp.'}, status=status.HTTP_400_BAD_REQUEST)
        students = {s.pk: s for s in SinhVien.objects.select_for_update().filter(pk__in=ids)}
        if len(students) != len(ids):
            return Response({'error': 'Có mã sinh viên không tồn tại.'}, status=status.HTTP_404_NOT_FOUND)
        prepared = []
        for row in rows:
            sid = str(row['ma_sinh_vien']).strip()
            if 'original' in row and row['original'] != {
                'khoa_tuyen_sinh': students[sid].khoa_tuyen_sinh,
                'ma_quy_che_dao_tao': students[sid].ma_quy_che_dao_tao or '',
            }:
                return Response({'error': f'Hồ sơ {sid} đã thay đổi. Hãy tải lại trước khi sửa.'}, status=409)
            year = row.get('khoa_tuyen_sinh')
            if year in ('', None):
                parsed_year = None
            else:
                try:
                    parsed_year = int(year)
                except (TypeError, ValueError):
                    return Response({'error': f'Khóa tuyển sinh không hợp lệ: {sid}.'}, status=status.HTTP_400_BAD_REQUEST)
                if not 1900 <= parsed_year <= 2200:
                    return Response({'error': f'Năm tuyển sinh ngoài phạm vi hợp lệ: {sid}.'}, status=status.HTTP_400_BAD_REQUEST)
            rule = normalize_regulation_code(row.get('ma_quy_che_dao_tao', ''))
            if len(rule) > 100:
                return Response({'error': f'Mã quy chế quá dài: {sid}.'}, status=status.HTTP_400_BAD_REQUEST)
            prepared.append((sid, parsed_year, rule or None))

        def _apply():
            cur_students = {s.pk: s for s in SinhVien.objects.select_for_update().filter(pk__in=ids)}
            for sid, parsed_year, rule in prepared:
                student = cur_students[sid]
                student.khoa_tuyen_sinh = parsed_year
                student.ma_quy_che_dao_tao = rule
                student.save(update_fields=['khoa_tuyen_sinh', 'ma_quy_che_dao_tao'])
            AuditLog.objects.create(actor=request.user, action=f'Cập nhật thông tin khóa/quy chế cho {len(cur_students)} sinh viên')
            return Response({'status': 'success', 'updated': len(cur_students)})

        if settings.FIREBASE_NATIVE_CONFIG:
            from .views_common import apply_native_plan
            _, res = apply_native_plan(
                'student_regulation_update',
                request.user,
                tracked=[(SinhVien, {'pk': sid}) for sid in ids],
                execute=_apply,
            )
            return res
        return _apply()
