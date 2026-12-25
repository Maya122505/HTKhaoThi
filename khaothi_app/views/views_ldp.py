from ..services.scheduling import available_lecturers, busy_invigilators, semester_code
from django.shortcuts import render
from django.conf import settings
from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework import status
from ..models import KyThi, CaThi, LichThi, TuiPhach, QuyetToanThuLao, DonPhucKhao, AuditLog, YeuCauThayTheCoiThi, GiangVien, PhanCongCoiThi, BangDiemHocPhan, LopHocPhan, HocPhan, SinhVien, User
from ..serializers import KyThiSerializer
from django.utils import timezone
from django.db import transaction
from ..services.services_tkt import PhucKhaoService
from .views_common import ensure_actor_logged_in, RoleAPIView
from ..services.firestore_repository import FirestoreRepository

def ldp_view(request):
    """
    Lãnh đạo phòng (LDP) Portal view.
    """
    ensure_actor_logged_in(request, 'ldp')
    return render(request, 'khaothi_app/ldp/giaodienLDP.html')

class KyThiPheDuyetAPI(RoleAPIView):
    required_roles = ('ldp',)
    """
    API cho LDP xem và phê duyệt các Kỳ thi.
    """
    def get(self, request, *args, **kwargs):
        """
        Lấy danh sách tất cả các kỳ thi.
        """
        if getattr(settings, 'FIREBASE_READS', False):
            exams = FirestoreRepository(KyThi).list()
            shifts = FirestoreRepository(CaThi).list()
            counts = {}
            for shift in shifts:
                key = shift.get('ky_thi_id')
                counts[key] = counts.get(key, 0) + 1
            result = []
            for row in exams:
                item = {'ma_ky_thi': row.get('_source_pk')}
                for field in KyThi._meta.concrete_fields:
                    if not field.primary_key:
                        item[field.name] = row.get(field.attname)
                item['ca_thi_count'] = counts.get(row.get('_source_pk'), 0)
                result.append(item)
            return Response(result)
        ky_this = KyThi.objects.all()
        serializer = KyThiSerializer(ky_this, many=True)
        return Response(serializer.data)

    @transaction.atomic
    def post(self, request, *args, **kwargs):
        """
        Phê duyệt một kỳ thi.
        """
        ky_thi_id = request.data.get('ma_ky_thi')
        if not ky_thi_id:
            return Response({"error": "Thiếu mã kỳ thi."}, status=status.HTTP_400_BAD_REQUEST)

        try:
            ky_thi = KyThi.objects.select_for_update().get(ma_ky_thi=ky_thi_id)
            if ky_thi.trang_thai not in ('MoiTao', 'DangDienRa'):
                return Response({'error': 'Kỳ thi không ở trạng thái chờ phê duyệt.'}, status=status.HTTP_409_CONFLICT)

            def _apply():
                cur = KyThi.objects.select_for_update().get(ma_ky_thi=ky_thi_id)
                cur.trang_thai = 'DaPheDuyet'
                cur.nguoi_phe_duyet = request.user
                cur.ngay_phe_duyet = timezone.now()
                cur.save()
                AuditLog.objects.create(actor=request.user, action=f'Phê duyệt kỳ thi {cur.ma_ky_thi}')
                return Response(KyThiSerializer(cur).data, status=status.HTTP_200_OK)

            if settings.FIREBASE_NATIVE_PLANNING:
                from .views_common import apply_native_plan
                _, res = apply_native_plan(
                    'exam_approve',
                    request.user,
                    tracked=[(KyThi, {'pk': ky_thi.pk})],
                    execute=_apply,
                )
                return res
            return _apply()
        except KyThi.DoesNotExist:
            return Response({"error": "Không tìm thấy kỳ thi."}, status=status.HTTP_404_NOT_FOUND)


class PheDuyetAPI(RoleAPIView):
    required_roles = ('ldp',)
    @transaction.atomic
    def post(self, request, *args, **kwargs):
        mat_khau = request.data.get('password')
        loai_phe_duyet = request.data.get('type') # 'diem', 'phuc_khao', 'thu_lao'
        targets = request.data.get('targets', [])
        if not isinstance(targets, list) or not targets or any(not isinstance(t, str) or not t for t in targets) or len(targets) != len(set(targets)):
            return Response({'error': 'Danh sách phê duyệt không hợp lệ.'}, status=status.HTTP_400_BAD_REQUEST)

        if not request.user.check_password(mat_khau):
            return Response({'error': 'Mật khẩu không chính xác'}, status=status.HTTP_401_UNAUTHORIZED)
        
        now = timezone.now()
        
        if loai_phe_duyet == 'diem':
            if settings.FIREBASE_NATIVE_SCORES:
                from ..services.firestore_scores import lock_writer
                lock_writer()
            qs = TuiPhach.objects.select_for_update().filter(
                ma_tui__in=targets, trang_thai='KhoaDaPheDuyet', ngay_duyet_diem__isnull=True)
            from ..services.services_tkt import reconciliation_problem
            locked = list(qs.prefetch_related('danh_sach_phach__doi_soat'))
            if len(locked) != len(targets):
                return Response({'error': 'Có túi phách không tồn tại hoặc chưa đủ điều kiện phê duyệt.'}, status=status.HTTP_409_CONFLICT)
            from ..services.exam_lock import require_open
            require_open(bag.ky_thi_id for bag in locked)
            for bag in locked:
                problem = reconciliation_problem(bag, list(bag.danh_sach_phach.all()))
                if problem:
                    return Response({'error': f'{bag.pk} · {problem}'}, status=409)
            if settings.FIREBASE_NATIVE_SCORES:
                from ..services.firestore_reconciliation import approve
                from .views_common import apply_native_score
                apply_native_score(approve, locked, request.user, ordered_ids=targets)
                return Response({'status': 'success', 'message': 'Phê duyệt thành công'})
            qs.update(nguoi_duyet_diem=request.user, ngay_duyet_diem=now, trang_thai='DaDuyetBangDiem', updated_at=now)
        elif loai_phe_duyet == 'phuc_khao':
            if settings.FIREBASE_NATIVE_APPEALS:
                from ..services.firestore_scores import lock_writer
                lock_writer()
            qs = DonPhucKhao.objects.select_for_update().filter(ma_don__in=targets, trang_thai='DaXuLy', ma_phach__isnull=False, diem_phuc_khao_cuoi__isnull=False)
            if qs.count() != len(set(targets)):
                return Response({'error': 'Có đơn phúc khảo không tồn tại hoặc chưa đủ điều kiện phê duyệt.'}, status=status.HTTP_409_CONFLICT)
            if settings.FIREBASE_NATIVE_APPEALS:
                from ..services.firestore_appeals import approve
                from .views_common import apply_native_score
                apply_native_score(approve, list(qs), request.user, targets)
                return Response({'status': 'success', 'message': 'Phê duyệt thành công'})
            for don in qs:
                try:
                    PhucKhaoService.phe_duyet_phuc_khao(don.ma_don, request.user)
                except ValueError as exc:
                    transaction.set_rollback(True)
                    return Response({'error': str(exc)}, status=409)
                don.refresh_from_db()
                don.trang_thai = 'DaHoanThanh'
                don.ngay_hoan_thanh = now
                don.save(update_fields=['trang_thai', 'ngay_hoan_thanh', 'updated_at'])
        elif loai_phe_duyet == 'diem_hoc_phan':
            if any(not t.isascii() or not t.isdigit() or len(t) > 18 for t in targets):
                return Response({'error': 'Mã bảng điểm không hợp lệ.'}, status=400)
            rows = list(BangDiemHocPhan.objects.select_for_update().filter(pk__in=targets, trang_thai='ChoDuyet'))
            if len(rows) != len(targets):
                return Response({'error': 'Có điểm học phần không tồn tại hoặc không còn chờ phê duyệt.'}, status=status.HTTP_409_CONFLICT)
            from ..models import ComponentSheet
            sheets = ComponentSheet.objects.select_for_update().filter(course_id__in=[r.lop_hp_id for r in rows])
            if sheets.filter(sealed_at__isnull=True).exists() or sheets.filter(requests__status='PENDING').exists():
                return Response({'error': 'Bảng điểm thành phần đang mở hoặc có yêu cầu mở khóa.'}, status=409)
            if 'versions' in request.data:
                versions = request.data['versions']
                if not isinstance(versions, dict) or any(
                    versions.get(str(row.pk)) != row.ngay_tong_hop.isoformat() for row in rows
                ):
                    return Response({'error': 'Bảng điểm đã được trình lại. Vui lòng tải lại để đối chiếu.'}, status=409)
            if any(row.chi_tiet_tinh_diem.get('can_tong_hop_lai') for row in rows):
                return Response({'error': 'Điểm nguồn đã thay đổi. Cần tổng hợp lại trước khi duyệt.'}, status=409)
            from ..services.catalog import eligible_enrollments
            for course_id in {row.lop_hp_id for row in rows}:
                eligible, _, block = eligible_enrollments(course_id, with_review=True)
                if block:
                    return Response({'error': block}, status=409)
                requested = {row.sinh_vien_id for row in rows if row.lop_hp_id == course_id}
                if not requested.issubset(eligible.values_list('sinh_vien_id', flat=True)):
                    return Response({'error': 'Điểm chờ duyệt ngoài danh sách đủ điều kiện. Cần đối chiếu lại.'}, status=409)
            from ..services.results import record
            for row in rows:
                row.trang_thai = 'DaDuyet'
                row.nguoi_duyet = request.user
                row.ngay_duyet = now
                row.save(update_fields=['trang_thai', 'nguoi_duyet', 'ngay_duyet'])
                record(row, 'Phê duyệt', request.user)
        elif loai_phe_duyet == 'thu_lao':
            qs = QuyetToanThuLao.objects.select_for_update().filter(ma_quyet_toan__in=targets, ngay_duyet__isnull=True)
            if qs.count() != len(set(targets)):
                return Response({'error': 'Có quyết toán không tồn tại hoặc đã duyệt.'}, status=status.HTTP_409_CONFLICT)
            qs.update(nguoi_duyet=request.user, ngay_duyet=now)
        else:
            return Response({'error': 'Loại phê duyệt không hợp lệ'}, status=status.HTTP_400_BAD_REQUEST)

        AuditLog.objects.create(actor=request.user, action=f'Phê duyệt {loai_phe_duyet}: {", ".join(map(str, targets))}')
        return Response({'status': 'success', 'message': 'Phê duyệt thành công'}, status=status.HTTP_200_OK)


class SemesterProgressAPI(RoleAPIView):
    required_roles = ('ldp',)

    def get(self, request):
        from ..models import LopHocPhan, LopHocPhanSinhVien

        if getattr(settings, 'FIREBASE_READS', False):
            class_rows = FirestoreRepository(LopHocPhan).list()
            class_rows.sort(key=lambda row: (row['hoc_ky'], row['_source_pk']))
            class_rows.sort(key=lambda row: row['nam_hoc'], reverse=True)
            course_rows = {r.get('_source_pk'): r for r in FirestoreRepository(HocPhan).list()}
            classes = {}
            for course in class_rows:
                subject = course_rows.get(course.get('hoc_phan_id'), {})
                classes[course.get('_source_pk')] = {
                    'lop_hp': course.get('_source_pk'),
                    'hoc_phan': subject.get('ten_hoc_phan'),
                    'nam_hoc': course.get('nam_hoc'),
                    'hoc_ky': semester_code(course.get('hoc_ky', '')),
                    'ghi_danh': 0, 'du_dieu_kien': 0, 'chua_tong_hop': 0,
                    'cho_duyet': 0, 'can_tong_hop_lai': 0, 'da_duyet': 0,
                    'ngoai_danh_sach': 0,
                }
            statuses = {}
            for total in FirestoreRepository(BangDiemHocPhan).list():
                detail = total.get('chi_tiet_tinh_diem') or {}
                state = 'da_duyet' if total.get('trang_thai') == 'DaDuyet' else (
                    'can_tong_hop_lai' if detail.get('can_tong_hop_lai') else 'cho_duyet')
                statuses[(total.get('lop_hp_id'), total.get('sinh_vien_id'))] = state
            from ..services.eligibility import decisions_firestore
            effective = decisions_firestore(class_rows)
            for key, (_, block) in effective.items():
                classes[key]['eligibility_block'] = block
            for enrollment in FirestoreRepository(LopHocPhanSinhVien).list():
                class_id = enrollment.get('lop_hp_id')
                if class_id not in classes:
                    continue
                item = classes[class_id]
                item['ghi_danh'] += 1
                eligible = enrollment.get('is_eligible')
                if class_id in effective:
                    eligible = enrollment['sinh_vien_id'] in effective[class_id][0]
                item['du_dieu_kien'] += int(bool(eligible))
                item[statuses.pop((class_id, enrollment.get('sinh_vien_id')), 'chua_tong_hop')] += 1
            for class_id, _ in statuses:
                if class_id in classes:
                    classes[class_id]['ngoai_danh_sach'] += 1
            return Response(list(classes.values()), headers={'Cache-Control': 'private, no-store'})

        # Count enrollments, not distinct people. Do not infer a failing score from ineligibility.
        classes = {}
        for course in LopHocPhan.objects.select_related('hoc_phan').order_by('-nam_hoc', 'hoc_ky', 'pk'):
            classes[course.pk] = {
                'lop_hp': course.pk, 'hoc_phan': course.hoc_phan.ten_hoc_phan,
                'nam_hoc': course.nam_hoc, 'hoc_ky': semester_code(course.hoc_ky),
                'ghi_danh': 0, 'du_dieu_kien': 0, 'chua_tong_hop': 0, 'cho_duyet': 0,
                'can_tong_hop_lai': 0, 'da_duyet': 0, 'ngoai_danh_sach': 0,
            }
        statuses = {}
        for total in BangDiemHocPhan.objects.only('lop_hp_id', 'sinh_vien_id', 'trang_thai', 'chi_tiet_tinh_diem').iterator():
            state = 'da_duyet' if total.trang_thai == 'DaDuyet' else (
                'can_tong_hop_lai' if total.chi_tiet_tinh_diem.get('can_tong_hop_lai') else 'cho_duyet')
            statuses[total.lop_hp_id, total.sinh_vien_id] = state
        from ..services.eligibility import decisions
        effective = decisions(list(classes))
        for key, (_, block) in effective.items():
            classes[key]['eligibility_block'] = block
        for course_id, student_id, eligible in LopHocPhanSinhVien.objects.values_list(
                'lop_hp_id', 'sinh_vien_id', 'is_eligible').iterator():
            item = classes[course_id]
            item['ghi_danh'] += 1
            if course_id in effective:
                eligible = student_id in effective[course_id][0]
            item['du_dieu_kien'] += int(eligible)
            item[statuses.pop((course_id, student_id), 'chua_tong_hop')] += 1
        for course_id, _ in statuses:
            classes[course_id]['ngoai_danh_sach'] += 1
        return Response(list(classes.values()), headers={'Cache-Control': 'private, no-store'})


class BangDiemHocPhanAPI(RoleAPIView):
    required_roles = ('ldp',)

    def get(self, request):
        if getattr(settings, 'FIREBASE_READS', False):
            state = request.query_params.get('trang_thai')
            filters = {'trang_thai': state} if state in ('ChoDuyet', 'DaDuyet') else None
            rows = FirestoreRepository(BangDiemHocPhan).list(filters=filters)
            classes = {r.get('_source_pk'): r for r in FirestoreRepository(LopHocPhan).list()}
            courses = {r.get('_source_pk'): r for r in FirestoreRepository(HocPhan).list()}
            students = {r.get('_source_pk'): r for r in FirestoreRepository(SinhVien).list()}
            users = {r.get('_source_pk'): r for r in FirestoreRepository(User).list()}
            result = []
            for row in rows:
                course_class = classes.get(row.get('lop_hp_id'), {})
                course = courses.get(course_class.get('hoc_phan_id'), {})
                student = students.get(row.get('sinh_vien_id'), {})
                creator = users.get(row.get('nguoi_tong_hop_id'), {})
                approver = users.get(row.get('nguoi_duyet_id'), {})
                result.append({
                    'nam_hoc': course_class.get('nam_hoc'),
                    'hoc_ky': semester_code(course_class.get('hoc_ky', '')),
                    'id': row.get('_source_pk'),
                    'lop_hp': row.get('lop_hp_id'),
                    'hoc_phan': course.get('ten_hoc_phan'),
                    'ma_sinh_vien': row.get('sinh_vien_id'),
                    'ho_ten': student.get('ho_ten'),
                    'diem_tong_ket': str(row.get('diem_tong_ket')) if row.get('diem_tong_ket') is not None else None,
                    'xep_loai_diem': row.get('xep_loai_diem'),
                    'trang_thai': row.get('trang_thai'),
                    'ma_quy_che_dao_tao': row.get('ma_quy_che_dao_tao'),
                    'chi_tiet_tinh_diem': row.get('chi_tiet_tinh_diem') or {},
                    'nguoi_tong_hop': creator.get('full_name') or creator.get('username'),
                    'ngay_tong_hop': row.get('ngay_tong_hop'),
                    'nguoi_duyet': (approver.get('full_name') or approver.get('username')) if approver else '',
                    'ngay_duyet': row.get('ngay_duyet'),
                })
            result.sort(key=lambda item: (item.get('trang_thai') or '', item.get('lop_hp') or '', item.get('ma_sinh_vien') or ''))
            return Response(result)
        rows = BangDiemHocPhan.objects.select_related('lop_hp__hoc_phan', 'sinh_vien', 'nguoi_tong_hop', 'nguoi_duyet').order_by('trang_thai', 'lop_hp_id', 'sinh_vien_id')
        state = request.query_params.get('trang_thai')
        if state in ('ChoDuyet', 'DaDuyet'):
            rows = rows.filter(trang_thai=state)
        return Response([{
            'nam_hoc': row.lop_hp.nam_hoc, 'hoc_ky': semester_code(row.lop_hp.hoc_ky),
            'id': row.pk, 'lop_hp': row.lop_hp_id, 'hoc_phan': row.lop_hp.hoc_phan.ten_hoc_phan,
            'ma_sinh_vien': row.sinh_vien_id, 'ho_ten': row.sinh_vien.ho_ten,
            'diem_tong_ket': str(row.diem_tong_ket), 'xep_loai_diem': row.xep_loai_diem,
            'trang_thai': row.trang_thai,
            'ma_quy_che_dao_tao': row.ma_quy_che_dao_tao,
            'chi_tiet_tinh_diem': row.chi_tiet_tinh_diem,
            'nguoi_tong_hop': row.nguoi_tong_hop.full_name or row.nguoi_tong_hop.username,
            'ngay_tong_hop': row.ngay_tong_hop.isoformat(),
            'nguoi_duyet': (row.nguoi_duyet.full_name or row.nguoi_duyet.username) if row.nguoi_duyet else '',
            'ngay_duyet': row.ngay_duyet.isoformat() if row.ngay_duyet else None,
        } for row in rows])


class ThayTheCoiThiAPI(RoleAPIView):
    required_roles = ('ldp',)

    def get(self, request):
        if getattr(settings, 'FIREBASE_READS', False):
            rows = FirestoreRepository(YeuCauThayTheCoiThi).list()
            assignments = {r.get('_source_pk'): r for r in FirestoreRepository(PhanCongCoiThi).list()}
            lecturers = {r.get('_source_pk'): r for r in FirestoreRepository(GiangVien).list()}
            schedules = {r.get('_source_pk'): r for r in FirestoreRepository(LichThi).list()}
            classes = {r.get('_source_pk'): r for r in FirestoreRepository(LopHocPhan).list()}
            courses = {r.get('_source_pk'): r for r in FirestoreRepository(HocPhan).list()}
            result = []
            for row in rows:
                assignment = assignments.get(row.get('phan_cong_id'), {})
                original = lecturers.get(assignment.get('can_bo_id'), {})
                replacement = lecturers.get(row.get('can_bo_thay_the_id'), {})
                schedule = schedules.get(assignment.get('lich_thi_id'), {})
                lop = classes.get(schedule.get('lop_hp_id'), {})
                course = courses.get(lop.get('hoc_phan_id'), {})
                result.append({
                    'id': row.get('_source_pk'), 'phan_cong': row.get('phan_cong_id'),
                    'phan_cong_moi': row.get('phan_cong_moi_id'), 'lich_thi': assignment.get('lich_thi_id'),
                    'hoc_phan': course.get('ten_hoc_phan', ''),
                    'can_bo_goc': assignment.get('can_bo_id'), 'can_bo_goc_name': original.get('ho_ten'),
                    'ly_do': row.get('ly_do'), 'trang_thai': row.get('trang_thai'),
                    'can_bo_thay_the': row.get('can_bo_thay_the_id') or '',
                    'can_bo_thay_the_name': replacement.get('ho_ten', ''),
                    'ghi_chu_xu_ly': row.get('ghi_chu_xu_ly'),
                })
            candidates = [{'ma_giang_vien': row.get('_source_pk'), 'ho_ten': row.get('ho_ten')}
                          for row in FirestoreRepository(GiangVien).list()]
            return Response({'requests': result, 'candidates': candidates})
        rows = YeuCauThayTheCoiThi.objects.select_related(
            'phan_cong__lich_thi__lop_hp__hoc_phan', 'phan_cong__can_bo',
            'can_bo_thay_the', 'nguoi_lap', 'nguoi_xu_ly',
        ).order_by('-created_at')
        data = [{
            'id': row.pk,
            'phan_cong': row.phan_cong_id,
            'phan_cong_moi': row.phan_cong_moi_id,
            'lich_thi': row.phan_cong.lich_thi.ma_lich_thi,
            'hoc_phan': row.phan_cong.lich_thi.lop_hp.hoc_phan.ten_hoc_phan if row.phan_cong.lich_thi.lop_hp else '',
            'can_bo_goc': row.phan_cong.can_bo.ma_giang_vien,
            'can_bo_goc_name': row.phan_cong.can_bo.ho_ten,
            'ly_do': row.ly_do,
            'trang_thai': row.trang_thai,
            'can_bo_thay_the': row.can_bo_thay_the.ma_giang_vien if row.can_bo_thay_the else '',
            'can_bo_thay_the_name': row.can_bo_thay_the.ho_ten if row.can_bo_thay_the else '',
            'ghi_chu_xu_ly': row.ghi_chu_xu_ly,
        } for row in rows]
        return Response({'requests': data, 'candidates': list(available_lecturers().values('ma_giang_vien', 'ho_ten'))})

    @transaction.atomic
    def post(self, request):
        request_obj = YeuCauThayTheCoiThi.objects.select_for_update().select_related('phan_cong__lich_thi__ca_thi').filter(pk=request.data.get('id')).first()
        action = request.data.get('action')
        if not request_obj:
            return Response({'error': 'Không tìm thấy yêu cầu thay thế.'}, status=status.HTTP_404_NOT_FOUND)
        if request_obj.trang_thai != 'ChoXuLy':
            return Response({'error': 'Yêu cầu không còn ở trạng thái chờ xử lý.'}, status=status.HTTP_409_CONFLICT)

        def _apply():
            cur = YeuCauThayTheCoiThi.objects.select_for_update().select_related('phan_cong__lich_thi__ca_thi').get(pk=request_obj.pk)
            if action == 'reject':
                cur.trang_thai = 'TuChoi'
            elif action == 'approve':
                candidate = available_lecturers().select_for_update().filter(ma_giang_vien=request.data.get('can_bo_thay_the')).first()
                if not candidate:
                    return Response({'error': 'Cần chọn cán bộ thay thế hợp lệ.'}, status=status.HTTP_400_BAD_REQUEST)
                if candidate.pk == cur.phan_cong.can_bo_id:
                    return Response({'error': 'Cán bộ thay thế phải khác cán bộ gốc.'}, status=status.HTTP_400_BAD_REQUEST)
                if busy_invigilators(cur.phan_cong.lich_thi.ca_thi, [candidate]):
                    return Response({'error': 'Cán bộ thay thế đã có phân công trong ca thi này.'}, status=status.HTTP_409_CONFLICT)
                original = PhanCongCoiThi.objects.select_for_update().get(pk=cur.phan_cong_id)
                if original.trang_thai != 'HieuLuc':
                    return Response({'error': 'Phân công gốc đã được thay thế hoặc ngừng hiệu lực.'}, status=status.HTTP_409_CONFLICT)
                original.trang_thai = 'DaThayThe'
                original.save(update_fields=['trang_thai', 'updated_at'])
                new_assignment = PhanCongCoiThi.objects.create(
                    lich_thi=cur.phan_cong.lich_thi, can_bo=candidate,
                    vai_tro=cur.phan_cong.vai_tro, actual_hours=cur.phan_cong.actual_hours,
                    price_per_hour=cur.phan_cong.price_per_hour,
                )
                cur.can_bo_thay_the = candidate
                cur.phan_cong_moi = new_assignment
                cur.trang_thai = 'DaXuLy'
            else:
                return Response({'error': 'Action phải là approve hoặc reject.'}, status=status.HTTP_400_BAD_REQUEST)
            cur.nguoi_xu_ly = request.user
            cur.ngay_xu_ly = timezone.now()
            cur.ghi_chu_xu_ly = (request.data.get('ghi_chu_xu_ly') or '').strip()
            cur.save(update_fields=['can_bo_thay_the', 'phan_cong_moi', 'trang_thai', 'nguoi_xu_ly', 'ngay_xu_ly', 'ghi_chu_xu_ly', 'updated_at'])
            AuditLog.objects.create(actor=request.user, action=f'{action} yêu cầu thay thế coi thi {cur.pk}')
            return Response({'status': 'success', 'trang_thai': cur.trang_thai})

        if settings.FIREBASE_NATIVE_ABSENCE:
            from .views_common import apply_native_plan
            _, res = apply_native_plan(
                f'invigilator_replace_{action or "decide"}',
                request.user,
                tracked=[
                    (PhanCongCoiThi, {'lich_thi_id': request_obj.phan_cong.lich_thi_id}),
                    (YeuCauThayTheCoiThi, {'pk': request_obj.pk}),
                ],
                execute=_apply,
            )
            return res
        return _apply()


class CongBoDiemThiAPI(RoleAPIView):
    required_roles = ('ldp',)

    @transaction.atomic
    def post(self, request):
        from ..services.services_tkt import reconciliation_problem, score_stage
        if settings.FIREBASE_NATIVE_SCORES:
            from ..services.firestore_scores import lock_writer
            lock_writer()
        bag = TuiPhach.objects.select_for_update().filter(pk=request.data.get('ma_tui')).first()
        if not bag:
            return Response({'error': 'Không tìm thấy túi phách.'}, status=404)
        if bag.ngay_cong_bo_diem:
            return Response({'error': 'Đã ghi nhận công bố điểm.'}, status=409)
        codes = list(bag.danh_sach_phach.select_related('thi_sinh', 'doi_soat'))
        restored = bool(codes) and all(c.thi_sinh_id and c.thi_sinh.ngay_hoi_phach for c in codes)
        if not restored or score_stage(bag, restored) != 'DaDuyetBangDiem':
            return Response({'error': 'Cần LĐP duyệt bảng điểm và TKT hồi phách đầy đủ.'}, status=409)
        problem = reconciliation_problem(bag, codes)
        if problem or any(c.thi_sinh.diem_cuoi_cung != c.doi_soat.diem_cuoi_cung for c in codes):
            return Response({'error': problem or 'Điểm đã hồi phách không khớp kết quả đối soát.'}, status=409)
        if settings.FIREBASE_NATIVE_SCORES:
            from ..services.firestore_reconciliation import publish
            from .views_common import apply_native_score
            from django.utils.dateparse import parse_datetime
            event = apply_native_score(publish, bag, request.user)
            return Response({'ma_tui': bag.pk, 'ngay_cong_bo_diem': parse_datetime(event['timestamp'])})
        bag.ngay_cong_bo_diem = timezone.now()
        bag.nguoi_cong_bo_diem = request.user
        bag.save(update_fields=['ngay_cong_bo_diem', 'nguoi_cong_bo_diem', 'updated_at'])
        AuditLog.objects.create(actor=request.user, action=f'Ghi nhận công bố điểm thi {bag.pk}')
        return Response({'ma_tui': bag.pk, 'ngay_cong_bo_diem': bag.ngay_cong_bo_diem})


class CongBoPhucKhaoAPI(RoleAPIView):
    required_roles = ('ldp',)

    @transaction.atomic
    def post(self, request):
        if settings.FIREBASE_NATIVE_APPEALS:
            from ..services.firestore_scores import lock_writer
            lock_writer()
        ma_don = request.data.get('ma_don')
        don = DonPhucKhao.objects.select_for_update().filter(pk=ma_don).first()
        if not don:
            return Response({'error': 'Không tìm thấy đơn phúc khảo.'}, status=status.HTTP_404_NOT_FOUND)
        if don.trang_thai != 'DaHoanThanh' or don.diem_phuc_khao_cuoi is None:
            return Response({'error': 'Chỉ công bố đơn đã được LDP phê duyệt và có điểm cuối.'}, status=status.HTTP_409_CONFLICT)
        if don.ngay_cong_bo:
            return Response({'error': 'Kết quả đơn này đã được công bố.'}, status=status.HTTP_409_CONFLICT)
        if settings.FIREBASE_NATIVE_APPEALS:
            from ..services.firestore_appeals import publish
            from .views_common import apply_native_score
            from django.utils.dateparse import parse_datetime
            content = (request.data.get('noi_dung') or f'Kết quả phúc khảo chính thức: {don.diem_phuc_khao_cuoi}')
            if not isinstance(content, str):
                return Response({'error': 'Nội dung công bố không hợp lệ.'}, status=400)
            event = apply_native_score(publish, don, request.user, content.strip())
            return Response({'status': 'success', 'ma_don': don.pk, 'trang_thai': 'DaCongBo', 'ngay_cong_bo': parse_datetime(event['timestamp'])})
        don.ngay_cong_bo = timezone.now()
        don.nguoi_cong_bo = request.user
        don.noi_dung_cong_bo = (request.data.get('noi_dung') or f'Kết quả phúc khảo chính thức: {don.diem_phuc_khao_cuoi}').strip()
        don.trang_thai = 'DaCongBo'
        don.save(update_fields=['ngay_cong_bo', 'nguoi_cong_bo', 'noi_dung_cong_bo', 'trang_thai', 'updated_at'])
        AuditLog.objects.create(actor=request.user, action=f'Công bố kết quả phúc khảo {don.ma_don}')
        return Response({'status': 'success', 'ma_don': don.ma_don, 'trang_thai': don.trang_thai, 'ngay_cong_bo': don.ngay_cong_bo})
