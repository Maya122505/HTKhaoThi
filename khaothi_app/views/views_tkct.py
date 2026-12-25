from django.shortcuts import render
from django.conf import settings
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework import status
from rest_framework.exceptions import ValidationError
from django.db import transaction, connection, DatabaseError
from django.utils import timezone
import secrets
from ..models import TuiBaiThi, TuiPhach, MaPhach, HocPhan, LopHocPhan, CaThi, PhongThi, BoMon, DanhSachThiSinh, LichThi, AuditLog
from ..serializers import TuiBaiThiSerializer, TuiPhachSerializer
from .views_common import ensure_actor_logged_in, RoleAPIView
from ..services.firestore_repository import FirestoreRepository

def tkct_view(request):
    """
    Thư ký Chấm thi (TKCT) Portal view.
    """
    ensure_actor_logged_in(request, 'tkct')
    return render(request, 'khaothi_app/tkct/giaodienTKCT.html')

class TKCTDataAPI(RoleAPIView):
    required_roles = ('tkct',)
    """
    API cung cấp dữ liệu cho giao diện của Thư ký Chấm thi.
    """
    def get(self, request, *args, **kwargs):
        if getattr(settings, 'FIREBASE_READS', False):
            bags = FirestoreRepository(TuiBaiThi).list(
                filters={'trang_thai': 'DaThuHoi'}
            )
            schedules = {r.get('_source_pk'): r for r in FirestoreRepository(LichThi).list()}
            classes = {r.get('_source_pk'): r for r in FirestoreRepository(LopHocPhan).list()}
            courses = {r.get('_source_pk'): r for r in FirestoreRepository(HocPhan).list()}
            shifts = {r.get('_source_pk'): r for r in FirestoreRepository(CaThi).list()}
            rooms = {r['_source_pk']: r for r in FirestoreRepository(PhongThi).list()}
            departments = {r['_source_pk']: r for r in FirestoreRepository(BoMon).list()}

            def schedule_data(schedule, bag):
                lop = classes.get(schedule.get('lop_hp_id'), {})
                course = courses.get(lop.get('hoc_phan_id'), {})
                shift = shifts.get(schedule.get('ca_thi_id'), {})
                return {
                    'ma_lich_thi': schedule.get('_source_pk'),
                    'lop_hp': f"{course.get('ten_hoc_phan')} ({lop.get('_source_pk')})" if lop else None,
                    'ten_hoc_phan': course.get('ten_hoc_phan', ''),
                    'ca_thi': f"{shift.get('ten_ca')} - {shift.get('ngay_thi')}" if shift else schedule.get('ca_thi_id'),
                    'phong_thi': rooms.get(schedule.get('phong_thi_id'), {}).get('ten_phong'),
                    'ngay_thi': shift.get('ngay_thi'),
                    'so_luong_sv': schedule.get('so_luong_sv'),
                    'so_luong_bai': bag.get('so_luong_bai'),
                    'trang_thai_bai_thi': schedule.get('trang_thai_bai_thi'),
                }

            ready = []
            for bag in bags:
                schedule = schedules.get(bag.get('lich_thi_id'), {})
                if schedule.get('trang_thai_bai_thi') == 'DaChotCa' and (bag.get('so_luong_bai') or 0) > 0:
                    item = {key: bag.get(key) for key in ('ma_tui_bai', 'so_luong_bai', 'trang_thai')}
                    item['lich_thi'] = schedule_data(schedule, bag)
                    ready.append(item)
            phach_rows = FirestoreRepository(TuiPhach).list()
            phach = []
            for bag in phach_rows:
                course = courses.get(bag.get('hoc_phan_id'), {})
                phach.append({
                    'ma_tui': bag.get('_source_pk'),
                    'hoc_phan': f"{course.get('ten_hoc_phan')} ({course.get('_source_pk')})" if course else None,
                    'so_luong_bai': bag.get('so_luong_bai'),
                    'trang_thai': dict(TuiPhach.STATUS_CHOICES).get(bag.get('trang_thai'), bag.get('trang_thai')),
                    'faculty_id': departments.get(course.get('bo_mon_id'), {}).get('khoa_id') if course.get('bo_mon_id') else course.get('khoa_id'),
                })
            return Response({'tui_bai_thi_cho_lam_phach': ready, 'tui_phach_da_tao': phach}, status=status.HTTP_200_OK)
        # Lấy danh sách túi bài thi đang chờ làm phách
        tui_bai_thi_cho_lam_phach = TuiBaiThi.objects.filter(trang_thai='DaThuHoi', lich_thi__trang_thai_bai_thi='DaChotCa', so_luong_bai__gt=0).select_related('lich_thi__lop_hp__hoc_phan')
        
        # Lấy danh sách túi phách đã được tạo
        tui_phach_da_tao = TuiPhach.objects.all().select_related('hoc_phan')

        # Serialize dữ liệu
        tui_bai_thi_serializer = TuiBaiThiSerializer(tui_bai_thi_cho_lam_phach, many=True)
        tui_phach_serializer = TuiPhachSerializer(tui_phach_da_tao, many=True)

        data = {
            'tui_bai_thi_cho_lam_phach': tui_bai_thi_serializer.data,
            'tui_phach_da_tao': tui_phach_serializer.data,
        }
        return Response(data, status=status.HTTP_200_OK)


class TuiPhachAPI(RoleAPIView):
    required_roles = ('tkct',)
    @transaction.atomic
    def post(self, request, *args, **kwargs):
        # Tạo túi phách mới từ các túi bài thi
        tui_bais = request.data.get('tui_bais', [])
        if not isinstance(tui_bais, list) or not tui_bais or any(not isinstance(item, dict) for item in tui_bais):
            return Response({'error': 'Không có dữ liệu túi bài thi'}, status=status.HTTP_400_BAD_REQUEST)

        if settings.FIREBASE_NATIVE_ANONYMIZE:
            from ..services.firestore_anonymize import create_bags
            from ..services.firestore_attendance import project, AttendanceConflict
            from ..services.firebase_client import FirebaseConfigurationError
            from google.api_core.exceptions import GoogleAPICallError, RetryError
            try:
                if connection.vendor == 'sqlite':
                    with connection.cursor() as cursor:
                        cursor.execute('UPDATE khaothi_app_tuibaithi SET ma_tui_bai=ma_tui_bai WHERE 0')
                sources = []
                for item in tui_bais:
                    source_id = item.get('ma_tui_bai') or item.get('id')
                    source = TuiBaiThi.objects.select_related('lich_thi__lop_hp__hoc_phan', 'lich_thi__ca_thi__ky_thi').filter(pk=source_id).first()
                    if not source and item.get('ma_lich_thi'):
                        source = TuiBaiThi.objects.select_related('lich_thi__lop_hp__hoc_phan', 'lich_thi__ca_thi__ky_thi').filter(lich_thi_id=item['ma_lich_thi']).first()
                    if not source:
                        raise AttendanceConflict('Không tìm thấy túi bài thi.')
                    sources.append(source)
                project(create_bags(sources, request.user))
            except AttendanceConflict as exc:
                transaction.set_rollback(True)
                return Response({'error': str(exc)}, status=409)
            except (DatabaseError, FirebaseConfigurationError, GoogleAPICallError, RetryError, ValueError):
                transaction.set_rollback(True)
                return Response({'error': 'Chưa xác nhận được làm phách trên Firestore. Vui lòng tải lại.'}, status=503)
            return Response({'status': 'success', 'message': 'Tạo phách thành công'}, status=201)
        
        created_tuis = []
        for index, item in enumerate(tui_bais):
            source_id = item.get('ma_tui_bai') or item.get('id')
            source = TuiBaiThi.objects.select_for_update().select_related('lich_thi__lop_hp__hoc_phan', 'lich_thi__ca_thi__ky_thi').filter(ma_tui_bai=source_id).first()
            if not source and item.get('ma_lich_thi'):
                source = TuiBaiThi.objects.select_for_update().select_related('lich_thi__lop_hp__hoc_phan', 'lich_thi__ca_thi__ky_thi').filter(lich_thi_id=item['ma_lich_thi']).first()
            if not source:
                raise ValidationError(f'Không tìm thấy túi bài thi: {source_id or item.get("ma_lich_thi")}')
            if source.trang_thai != 'DaThuHoi':
                raise ValidationError(f'Túi {source.ma_tui_bai} chưa ở trạng thái sẵn sàng làm phách.')
            if source.lich_thi.trang_thai_bai_thi != 'DaChotCa':
                raise ValidationError(f'Lịch {source.lich_thi_id} chưa chốt ca coi thi.')
            if not source.lich_thi.lop_hp_id or not DanhSachThiSinh.objects.filter(lich_thi=source.lich_thi).exists():
                raise ValidationError(f'Lịch {source.lich_thi_id} thiếu lớp học phần hoặc danh sách thí sinh.')
            hoc_phan = source.lich_thi.lop_hp.hoc_phan
            ma_tui = f"TP-{source.lich_thi.ma_lich_thi}"
            tui_obj, created = TuiPhach.objects.get_or_create(
                ma_tui=ma_tui,
                defaults={'hoc_phan': hoc_phan, 'ky_thi': source.lich_thi.ky_thi, 'so_luong_bai': source.so_luong_bai, 'trang_thai': 'MoiTao'}
            )
            if not created and tui_obj.danh_sach_phach.exists():
                raise ValidationError(f'Túi phách {ma_tui} đã được tạo.')
            self.assign_codes(source.lich_thi, tui_obj)
            tui_obj.so_luong_bai = tui_obj.danh_sach_phach.count()
            tui_obj.save(update_fields=['so_luong_bai','updated_at'])
            AuditLog.objects.create(actor=request.user, action=f'Tạo túi phách {ma_tui}')
            source.trang_thai = 'DaLamPhach'
            source.save(update_fields=['trang_thai', 'updated_at'])
            source.lich_thi.trang_thai_bai_thi = 'DaLamPhach'
            source.lich_thi.save(update_fields=['trang_thai_bai_thi', 'updated_at'])
            created_tuis.append(tui_obj)

        return Response({'status': 'success', 'message': 'Tạo phách thành công'}, status=status.HTTP_201_CREATED)

    @transaction.atomic
    def patch(self, request, pk):
        if settings.FIREBASE_NATIVE_ANONYMIZE and connection.vendor == 'sqlite':
            with connection.cursor() as cursor:
                cursor.execute('UPDATE khaothi_app_tuiphach SET ma_tui=ma_tui WHERE 0')
        bag = TuiPhach.objects.select_for_update().filter(pk=pk).first()
        if not bag:
            raise ValidationError('Không tìm thấy túi phách.')
        codes = bag.danh_sach_phach.select_for_update()
        if (bag.trang_thai != 'MoiTao' or bag.phan_cong_cham.exists()
                or bag.giao_nhan_chi_tiet.exclude(phieu__trang_thai='DaHuy').exists()
                or codes.filter(diem_thi__isnull=False).exists()):
            raise ValidationError('Túi đã chuyển bước xử lý. Vui lòng tải lại.')
        if 'codes' in request.data:
            expected = list(codes.order_by('thi_sinh_id').values_list('ma_phach', flat=True))
            if not expected or len(expected) != bag.so_luong_bai or request.data['codes'] != expected:
                raise ValidationError('Mã phách không khớp danh sách hoặc thứ tự trong túi.')
            if settings.FIREBASE_NATIVE_ANONYMIZE:
                return _native_bag_transition(bag, request.user, verify=True)
            codes.update(trang_thai='DaKiemMa', updated_at=timezone.now())
            AuditLog.objects.create(actor=request.user, action=f'Đối chiếu mã phách túi {pk}')
            return Response({'status': 'success'})

        rooms = request.data.get('rooms')
        if (not isinstance(rooms, list) or not rooms or any(not isinstance(r, str) for r in rooms)
                or len(set(rooms)) != len(rooms)):
            raise ValidationError('Danh sách lịch thi không hợp lệ.')
        previous = set(codes.values_list('thi_sinh__lich_thi_id', flat=True))
        selected = set(rooms)
        if (sorted(previous) != request.data.get('original') or codes.exclude(trang_thai='MoiTao').exists()
                or codes.filter(doi_soat__isnull=False).exists() or codes.filter(don_phuc_khao__isnull=False).exists()):
            raise ValidationError('Túi đã thay đổi hoặc đã đối chiếu. Vui lòng tải lại.')
        if pk.startswith('TP-') and pk[3:] in previous and pk[3:] not in selected:
            raise ValidationError('Cần giữ lịch gốc tạo mã túi. Có thể hủy và tạo lại khi chưa bàn giao.')
        sources = list(TuiBaiThi.objects.select_for_update().filter(
            lich_thi_id__in=selected | previous, lich_thi__ca_thi__ky_thi_id=bag.ky_thi_id,
            lich_thi__lop_hp__hoc_phan_id=bag.hoc_phan_id,
            lich_thi__giao_nhan_chi_tiet__phieu__loai_phieu='TKT_TO_TKCT',
            lich_thi__giao_nhan_chi_tiet__phieu__trang_thai='DaHoanTat'
        ).select_related('lich_thi').distinct())
        if len(sources) != len(previous | selected):
            raise ValidationError('Các lịch phải cùng kỳ, cùng học phần và đã được bàn giao.')
        if settings.FIREBASE_NATIVE_ANONYMIZE:
            return _native_bag_modify(bag, request.user, sources, previous=previous, selected=selected)
        for source in sources:
            exam = source.lich_thi
            if exam.pk in previous & selected:
                continue
            if exam.pk in previous:
                outgoing = codes.filter(thi_sinh__lich_thi=exam)
                if source.trang_thai != 'DaLamPhach' or exam.trang_thai_bai_thi != 'DaLamPhach' or outgoing.filter(don_phuc_khao__isnull=False).exists():
                    raise ValidationError('Không thể tách lịch đã chuyển bước.')
                outgoing.delete()
                source.trang_thai, exam.trang_thai_bai_thi = 'DaThuHoi', 'DaChotCa'
            else:
                if source.trang_thai != 'DaThuHoi' or exam.trang_thai_bai_thi != 'DaChotCa':
                    raise ValidationError('Lịch chưa đủ điều kiện ghép túi.')
                self.assign_codes(exam, bag)
                source.trang_thai = exam.trang_thai_bai_thi = 'DaLamPhach'
            source.save(update_fields=['trang_thai','updated_at'])
            exam.save(update_fields=['trang_thai_bai_thi','updated_at'])
        bag.so_luong_bai = codes.count()
        bag.save(update_fields=['so_luong_bai','updated_at'])
        AuditLog.objects.create(actor=request.user, action=f'Điều chỉnh túi {pk} từ {sorted(previous)} sang {sorted(selected)}')
        return Response({'papers': bag.so_luong_bai})

    @staticmethod
    def assign_codes(exam, bag):
        students = DanhSachThiSinh.objects.select_for_update().filter(lich_thi=exam).exclude(trang_thai_diem_danh='Vang')
        if not students.exists() or students.filter(ma_phach__isnull=False).exists():
            raise ValidationError('Không có bài dự thi hoặc thí sinh đã có mã phách.')
        for student in students:
            code = 'PH-' + secrets.token_hex(12).upper()
            MaPhach.objects.create(ma_phach=code, tui_phach=bag, thi_sinh=student)

    @transaction.atomic
    def delete(self, request, pk, *args, **kwargs):
        if settings.FIREBASE_NATIVE_ANONYMIZE and connection.vendor == 'sqlite':
            with connection.cursor() as cursor:
                cursor.execute('UPDATE khaothi_app_tuiphach SET ma_tui=ma_tui WHERE 0')
        tui = TuiPhach.objects.select_for_update().filter(ma_tui=pk).first()
        if not tui:
            return Response({'error': 'Không tìm thấy túi phách.'}, status=status.HTTP_404_NOT_FOUND)
        if tui.trang_thai != 'MoiTao' or tui.phan_cong_cham.exists() or tui.giao_nhan_chi_tiet.exclude(phieu__trang_thai='DaHuy').exists() or tui.danh_sach_phach.filter(diem_thi__isnull=False).exists():
            return Response({'error': 'Chỉ được hủy túi phách chưa chấm hoặc chưa đối soát.'}, status=status.HTTP_409_CONFLICT)
        if not request.user.check_password(request.data.get('password')):
            return Response({'error': 'Mật khẩu không chính xác.'}, status=status.HTTP_401_UNAUTHORIZED)
        students = list(MaPhach.objects.filter(tui_phach=tui).values_list('thi_sinh_id', flat=True))
        lich_ids = list(DanhSachThiSinh.objects.filter(pk__in=students).values_list('lich_thi_id', flat=True))
        if settings.FIREBASE_NATIVE_ANONYMIZE:
            previous = set(lich_ids)
            sources = list(TuiBaiThi.objects.filter(lich_thi_id__in=previous).select_related('lich_thi'))
            if len(sources) != len(previous):
                return Response({'error': 'Thiếu túi bài gốc của mã phách.'}, status=409)
            return _native_bag_modify(tui, request.user, sources, previous=previous, selected=set(), cancel=True)
        TuiBaiThi.objects.filter(lich_thi_id__in=lich_ids, trang_thai='DaLamPhach').update(trang_thai='DaThuHoi', updated_at=timezone.now())
        LichThi.objects.filter(pk__in=lich_ids, trang_thai_bai_thi='DaLamPhach').update(trang_thai_bai_thi='DaChotCa', updated_at=timezone.now())
        tui.delete()
        AuditLog.objects.create(actor=request.user, action=f'Hủy túi phách {pk}')
        return Response({'status': 'success'})


class KhoaTuiPhachAPI(RoleAPIView):
    required_roles = ('tkct',)

    @transaction.atomic
    def post(self, request, pk, *args, **kwargs):
        if settings.FIREBASE_NATIVE_ANONYMIZE and connection.vendor == 'sqlite':
            with connection.cursor() as cursor:
                cursor.execute('UPDATE khaothi_app_tuiphach SET ma_tui=ma_tui WHERE 0')
        tui = TuiPhach.objects.select_for_update().filter(ma_tui=pk).first()
        if not tui:
            return Response({'error': 'Không tìm thấy túi phách.'}, status=status.HTTP_404_NOT_FOUND)
        if not request.user.check_password(request.data.get('password')):
            return Response({'error': 'Mật khẩu không chính xác.'}, status=status.HTTP_401_UNAUTHORIZED)
        if tui.trang_thai != 'MoiTao':
            return Response({'error': 'Túi phách không ở trạng thái có thể khóa.'}, status=status.HTTP_409_CONFLICT)
        if not tui.danh_sach_phach.exists() or tui.danh_sach_phach.count() != tui.so_luong_bai:
            return Response({'error': 'Túi phách chưa có đủ mã phách để khóa.'}, status=status.HTTP_409_CONFLICT)
        if settings.FIREBASE_NATIVE_ANONYMIZE:
            return _native_bag_transition(tui, request.user)
        tui.trang_thai = 'DaKhoa'
        tui.save(update_fields=['trang_thai', 'updated_at'])
        AuditLog.objects.create(actor=request.user, action=f'Khóa túi phách {pk}')
        return Response({'status': 'success'})


def _native_bag_transition(bag, actor, *, verify=False):
    from ..services.firestore_anonymize import transition_bag
    from ..services.firestore_attendance import project, AttendanceConflict
    from ..services.firebase_client import FirebaseConfigurationError
    from google.api_core.exceptions import GoogleAPICallError, RetryError
    try:
        project(transition_bag(bag, actor, verify=verify))
    except AttendanceConflict as exc:
        transaction.set_rollback(True)
        return Response({'error': str(exc)}, status=409)
    except (DatabaseError, FirebaseConfigurationError, GoogleAPICallError, RetryError, ValueError):
        transaction.set_rollback(True)
        return Response({'error': 'Chưa xác nhận được thao tác trên Firestore. Vui lòng tải lại.'}, status=503)
    return Response({'status': 'success'})


def _native_bag_modify(bag, actor, sources, *, previous, selected, cancel=False):
    from ..services.firestore_anonymize import modify_bag
    from ..services.firestore_attendance import project, AttendanceConflict
    from ..services.firebase_client import FirebaseConfigurationError
    from google.api_core.exceptions import GoogleAPICallError, RetryError
    try:
        event = modify_bag(bag, actor, sources, previous=previous, selected=selected, cancel=cancel)
        project(event)
    except AttendanceConflict as exc:
        transaction.set_rollback(True)
        return Response({'error': str(exc)}, status=409)
    except (DatabaseError, FirebaseConfigurationError, GoogleAPICallError, RetryError, ValueError):
        transaction.set_rollback(True)
        return Response({'error': 'Chưa xác nhận được thao tác trên Firestore. Vui lòng tải lại.'}, status=503)
    return Response({'status': 'success'} if cancel else {'papers': event['papers']})
