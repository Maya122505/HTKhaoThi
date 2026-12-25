from ..services.scheduling import available_lecturers
from ..services.faculty_scope import faculty_scope
from django.shortcuts import render
from django.conf import settings
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework import status
from rest_framework.exceptions import ValidationError, PermissionDenied
from django.db import transaction
from ..models import TuiPhach, GiangVien, NhanVien, PhanCongChamThi, AuditLog, DonPhucKhao, HocPhan, BoMon, User
from django.utils import timezone
from ..serializers import TuiPhachSerializer, GiangVienSerializer
from .views_common import ensure_actor_logged_in, RoleAPIView
from ..services.firestore_repository import FirestoreRepository

def dvcm_view(request):
    """
    Đơn vị chuyên môn (DVCM) Portal view.
    """
    ensure_actor_logged_in(request, 'dvcm')
    return render(request, 'khaothi_app/dvcm/giaodienDVCM.html')

class PheDuyetKhoaAPI(RoleAPIView):
    required_roles = ('dvcm',)

    @transaction.atomic
    def post(self, request):
        ids = request.data.get('targets')
        if not isinstance(ids, list) or not ids or any(not isinstance(x, str) or not x for x in ids) or len(set(ids)) != len(ids):
            return Response({'error': 'Danh sách túi phách không hợp lệ.'}, status=status.HTTP_400_BAD_REQUEST)
        if settings.FIREBASE_NATIVE_SCORES:
            from ..services.firestore_scores import lock_writer
            lock_writer()
        nhan_vien = NhanVien.objects.filter(user=request.user).first()
        if not nhan_vien or not nhan_vien.khoa_id:
            return Response({'error': 'Người dùng chưa được gán khoa.'}, status=status.HTTP_403_FORBIDDEN)
        bags = list(TuiPhach.objects.select_for_update().filter(faculty_scope('hoc_phan__', value=nhan_vien.khoa_id), pk__in=ids))
        if len(bags) != len(ids):
            return Response({'error': 'Có túi không tồn tại hoặc không thuộc khoa.'}, status=status.HTTP_403_FORBIDDEN)
        from ..services.services_tkt import score_stage, restored_bag
        from ..services.exam_lock import require_open
        require_open(b.ky_thi_id for b in bags)
        if any(score_stage(b, restored_bag(b)) != 'DaDoiChieu' for b in bags):
            return Response({'error': 'Chỉ duyệt túi đã đối chiếu hợp lệ.'}, status=status.HTTP_409_CONFLICT)
        if settings.FIREBASE_NATIVE_SCORES:
            from ..services.firestore_reconciliation import approve
            from .views_common import apply_native_score
            apply_native_score(approve, bags, request.user, faculty=nhan_vien, ordered_ids=ids)
            return Response({'status': 'success', 'count': len(ids)})
        now = timezone.now()
        TuiPhach.objects.filter(pk__in=ids).update(trang_thai='KhoaDaPheDuyet', nguoi_duyet_khoa=request.user, ngay_duyet_khoa=now, updated_at=now)
        AuditLog.objects.create(actor=request.user, action='Khoa phê duyệt túi phách: ' + ', '.join(ids))
        return Response({'status': 'success', 'count': len(ids)})

class DVCMDataAPI(RoleAPIView):
    required_roles = ('dvcm',)
    """
    API cung cấp dữ liệu cho giao diện của Đơn vị Chuyên môn.
    """
    def get(self, request, *args, **kwargs):
        user = request.user
        
        # Lấy thông tin khoa của nhân viên DVCM
        try:
            nhan_vien = NhanVien.objects.get(user=user)
            khoa_dvcm = nhan_vien.khoa
        except NhanVien.DoesNotExist:
            return Response({"error": "Không tìm thấy thông tin nhân viên cho người dùng này."}, status=status.HTTP_404_NOT_FOUND)

        if not khoa_dvcm:
            return Response({"error": "Người dùng không được gán vào khoa nào."}, status=status.HTTP_400_BAD_REQUEST)

        if getattr(settings, 'FIREBASE_READS', False):
            faculty_id = khoa_dvcm.pk
            courses = {r.get('_source_pk'): r for r in FirestoreRepository(HocPhan).list()}
            departments = {r.get('_source_pk'): r for r in FirestoreRepository(BoMon).list()}
            bags = []
            for row in FirestoreRepository(TuiPhach).list(filters={'trang_thai': 'DaGiaoDVCM'}):
                course = courses.get(row.get('hoc_phan_id'), {})
                department = departments.get(course.get('bo_mon_id'), {})
                if course.get('khoa_id') == faculty_id or department.get('khoa_id') == faculty_id:
                    bags.append({
                        'ma_tui': row.get('_source_pk'),
                        'hoc_phan': f"{course.get('ten_hoc_phan')} ({course.get('_source_pk')})" if course else None,
                        'so_luong_bai': row.get('so_luong_bai'),
                        'trang_thai': row.get('trang_thai'),
                        'faculty_id': faculty_id,
                    })
            users = {r.get('_source_pk'): r for r in FirestoreRepository(User).list()}
            lecturers = []
            for row in FirestoreRepository(GiangVien).list():
                department = departments.get(row.get('bo_mon_id'), {})
                if row.get('khoa_id') != faculty_id and department.get('khoa_id') != faculty_id:
                    continue
                account = users.get(row.get('user_id'), {})
                if account.get('role') != 'gv' or account.get('is_active') is False:
                    continue
                lecturers.append({
                    'ma_giang_vien': row.get('_source_pk'),
                    'ho_ten': row.get('ho_ten'),
                    'khoa': khoa_dvcm.ten_khoa,
                    'user_id': row.get('user_id'),
                })
            return Response({'tui_phach_cho_phan_cong': bags, 'danh_sach_giang_vien': lecturers}, status=status.HTTP_200_OK)

        # 1. Lấy danh sách túi phách đang chờ phân công chấm
        tui_phach_cho_phan_cong = TuiPhach.objects.filter(
            faculty_scope('hoc_phan__', value=khoa_dvcm.pk), trang_thai='DaGiaoDVCM',
        ).select_related('hoc_phan')

        # 2. Lấy danh sách giảng viên thuộc khoa
        giang_vien_khoa = available_lecturers().filter(faculty_scope(value=khoa_dvcm.pk))

        # Serialize dữ liệu
        tui_phach_serializer = TuiPhachSerializer(tui_phach_cho_phan_cong, many=True)
        giang_vien_serializer = GiangVienSerializer(giang_vien_khoa, many=True)
        giang_vien_data = []
        for gv in giang_vien_khoa.select_related('user'):
            giang_vien_data.append({
                'ma_giang_vien': gv.ma_giang_vien,
                'ho_ten': gv.ho_ten,
                'khoa': str(gv.effective_khoa) if gv.effective_khoa else '',
                'user_id': gv.user_id,
            })

        data = {
            'tui_phach_cho_phan_cong': tui_phach_serializer.data,
            'danh_sach_giang_vien': giang_vien_data,
        }
        return Response(data, status=status.HTTP_200_OK)


class PhanCongChamAPI(RoleAPIView):
    required_roles = ('dvcm',)
    @transaction.atomic
    def post(self, request, *args, **kwargs):
        phan_congs = request.data.get('phan_congs', [])
        if not isinstance(phan_congs, list) or not phan_congs or any(not isinstance(pc, dict) for pc in phan_congs):
            return Response({'error': 'Không có dữ liệu phân công'}, status=status.HTTP_400_BAD_REQUEST)
        
        try:
            nhan_vien = NhanVien.objects.get(user=request.user)
        except NhanVien.DoesNotExist:
            return Response({'error': 'Không tìm thấy hồ sơ ĐVCM.'}, status=status.HTTP_403_FORBIDDEN)
        if not nhan_vien.khoa:
            return Response({'error': 'ĐVCM chưa được gán khoa.'}, status=status.HTTP_400_BAD_REQUEST)
        validated = []
        seen = set()
        for pc in phan_congs:
            tui_id = pc.get('tui_phach')
            gv1_id = pc.get('gv1')
            gv2_id = pc.get('gv2')
            if not all(isinstance(value, str) and value for value in (tui_id, gv1_id, gv2_id)):
                raise ValidationError('Cần mã túi và hai mã giảng viên.')
            if tui_id in seen:
                raise ValidationError('Túi phách bị lặp trong danh sách phân công.')
            seen.add(tui_id)
            tui = TuiPhach.objects.select_for_update().select_related('hoc_phan').filter(ma_tui=tui_id).first()
            gv1 = available_lecturers().filter(ma_giang_vien=gv1_id).first()
            gv2 = available_lecturers().filter(ma_giang_vien=gv2_id).first()

            if not tui or not tui.hoc_phan_id or tui.hoc_phan.effective_khoa_id != nhan_vien.khoa_id:
                raise PermissionDenied(f'Túi phách {tui_id} không thuộc phạm vi quản lý.')
            if tui.trang_thai != 'DaGiaoDVCM':
                raise ValidationError(f'Túi phách {tui_id} chưa sẵn sàng phân công.')
            if not gv1 or not gv2:
                raise ValidationError('Cần hai giảng viên có tài khoản GV đang hoạt động.')
            if gv1.pk == gv2.pk:
                raise ValidationError('Hai cán bộ chấm phải là hai người khác nhau.')
            if gv1.effective_khoa_id != nhan_vien.khoa_id or gv2.effective_khoa_id != nhan_vien.khoa_id:
                raise ValidationError('Cán bộ chấm phải thuộc cùng khoa với ĐVCM.')
            validated.append((tui, gv1, gv2))

        def _apply():
            for tui, gv1, gv2 in validated:
                cur = TuiPhach.objects.select_for_update().get(pk=tui.pk)
                for number, gv in ((1, gv1), (2, gv2)):
                    PhanCongChamThi.objects.update_or_create(
                        tui_phach=cur, vai_tro=f'Cán bộ chấm thi {number}', loai_phan_cong='ChamChinh',
                        defaults={'giang_vien': gv}
                    )
                cur.trang_thai = 'DangCham'
                cur.save(update_fields=['trang_thai', 'updated_at'])
                AuditLog.objects.create(actor=request.user, action=f'Phân công chấm túi {cur.pk}: {gv1.pk}, {gv2.pk}')
            return Response({'status': 'success', 'message': 'Phân công thành công'}, status=status.HTTP_201_CREATED)

        if settings.FIREBASE_NATIVE_PLANNING:
            from .views_common import apply_native_plan
            tracked = []
            for tui, _, _ in validated:
                tracked.append((TuiPhach, {'pk': tui.pk}))
                tracked.append((PhanCongChamThi, {'tui_phach_id': tui.pk}))
            _, res = apply_native_plan(
                'grading_assign',
                request.user,
                tracked=tracked,
                execute=_apply,
            )
            return res
        return _apply()


class PhanCongPhucKhaoAPI(RoleAPIView):
    required_roles = ('dvcm',)

    @transaction.atomic
    def post(self, request):
        assignments = request.data.get('assignments', [])
        if not isinstance(assignments, list) or not assignments:
            return Response({'error': 'Danh sách phân công không được rỗng.'}, status=status.HTTP_400_BAD_REQUEST)
        if settings.FIREBASE_NATIVE_APPEALS:
            from ..services.firestore_scores import lock_writer
            lock_writer()
        nv = NhanVien.objects.filter(user=request.user).first()
        if not nv or not nv.khoa_id:
            return Response({'error': 'ĐVCM chưa được gán khoa.'}, status=status.HTTP_403_FORBIDDEN)
        seen = set()
        validated = []
        for item in assignments:
            if not isinstance(item, dict):
                return Response({'error': 'Dữ liệu phân công không hợp lệ.'}, status=status.HTTP_400_BAD_REQUEST)
            ma_don, ma_gv = item.get('don_phuc_khao'), item.get('giang_vien')
            if not isinstance(ma_don, str) or not isinstance(ma_gv, str) or ma_don in seen:
                return Response({'error': 'Dữ liệu phân công không hợp lệ hoặc bị trùng.'}, status=status.HTTP_400_BAD_REQUEST)
            seen.add(ma_don)
            don = DonPhucKhao.objects.select_for_update().select_related(
                'hoc_phan', 'lich_thi__lop_hp__hoc_phan',
                'ma_phach__thi_sinh__lich_thi__lop_hp__hoc_phan', 'ma_phach__tui_phach__hoc_phan').filter(pk=ma_don).first()
            gv = available_lecturers().filter(pk=ma_gv).first()
            if not don or not don.effective_hoc_phan_id or don.effective_hoc_phan.effective_khoa_id != nv.khoa_id:
                return Response({'error': f'Đơn {ma_don} không thuộc phạm vi khoa.'}, status=status.HTTP_403_FORBIDDEN)
            if not gv or gv.effective_khoa_id != nv.khoa_id:
                return Response({'error': 'Giảng viên phải thuộc cùng khoa.'}, status=status.HTTP_400_BAD_REQUEST)
            if don.ma_phach_id and PhanCongChamThi.objects.filter(tui_phach=don.ma_phach.tui_phach, giang_vien=gv, loai_phan_cong='ChamChinh').exists():
                return Response({'error': 'Giảng viên chấm phúc khảo không được trùng cán bộ chấm lần đầu.'}, status=status.HTTP_409_CONFLICT)
            if don.trang_thai not in ('ChoXuLy', 'DangXuLy'):
                return Response({'error': f'Đơn {ma_don} không ở trạng thái có thể phân công.'}, status=status.HTTP_409_CONFLICT)
            if don.requires_custody and (not don.ngay_rut_bai or don.giao_nhan_chi_tiet.filter(
                    phieu__loai_phieu='TKT_TO_DVCM_PHUC_KHAO').exclude(phieu__trang_thai='DaHuy').exists()):
                return Response({'error': 'Chỉ phân công sau khi rút bài và trước khi bàn giao.'}, status=409)
            validated.append((don, gv))

        if settings.FIREBASE_NATIVE_APPEALS:
            from ..services.firestore_appeals import assign
            from .views_common import apply_native_score
            apply_native_score(assign, validated, request.user, nv)
            return Response({'status': 'success', 'count': len(assignments)}, status=status.HTTP_201_CREATED)
        for don, gv in validated:
            don.nguoi_cham_phuc_khao = gv.user or None
            don.trang_thai = 'DangXuLy'
            don.save(update_fields=['nguoi_cham_phuc_khao', 'trang_thai', 'updated_at'])
            AuditLog.objects.create(actor=request.user, action=f'Phân công phúc khảo {don.ma_don} cho {gv.ma_giang_vien}')
        return Response({'status': 'success', 'count': len(assignments)}, status=status.HTTP_201_CREATED)
