from django.shortcuts import render
from django.conf import settings
from .views_common import ensure_actor_logged_in, RoleAPIView

from rest_framework.views import APIView
from rest_framework.response import Response
from rest_framework import status
from django.db import transaction, connection, DatabaseError
from django.utils import timezone
from decimal import Decimal, InvalidOperation
from ..models import (DiemThi, MaPhach, GiangVien, TuiPhach, PhanCongChamThi, PhanCongCoiThi, AuditLog,
                      CauHinhThoiGianDotThi, LopHocPhan, LopHocPhanSinhVien, CauHinhDiemHocPhan,
                      BangDiemHocPhan, LichSuDiemThanhPhan)
from ..services.regulation_codes import normalize_regulation_code
from ..services.component_grades import GradeBook, GradeError

from ..services.result_calc import _grade_inputs, _resolved_exam_grade, calculate
from ..services.results import record
from ..services.firestore_repository import FirestoreRepository, model_from_record
from ..models import HocPhan, User

def gv_view(request):
    """
    Giảng viên / Cán bộ chấm thi Portal view.
    """
    ensure_actor_logged_in(request, 'gv')
    return render(request, 'khaothi_app/gv/giaodienGV.html')


class NopDiemAPI(RoleAPIView):
    required_roles = ('gv',)

    @transaction.atomic
    def post(self, request, *args, **kwargs):
        if settings.FIREBASE_NATIVE_SCORES and connection.vendor == 'sqlite':
            with connection.cursor() as cursor:
                cursor.execute('UPDATE khaothi_app_diemthi SET id=id WHERE 0')
        diem_data = request.data.get('diem_data', [])
        try:
            lan_cham = int(request.data.get('lan_cham', 1))
        except (TypeError, ValueError):
            return Response({'error': 'Lần chấm không hợp lệ.'}, status=status.HTTP_400_BAD_REQUEST)
        tui_id = request.data.get('tui_phach')
        gv = GiangVien.objects.filter(user=request.user).first()
        
        if not gv:
            return Response({'error': 'Người dùng không phải là Giảng viên'}, status=status.HTTP_403_FORBIDDEN)
        tui = TuiPhach.objects.select_for_update().filter(ma_tui=tui_id).first()
        if not tui:
            return Response({'error': 'Không tìm thấy túi phách.'}, status=status.HTTP_404_NOT_FOUND)
        assignment = PhanCongChamThi.objects.filter(tui_phach=tui, giang_vien=gv, loai_phan_cong='ChamChinh', vai_tro=f'Cán bộ chấm thi {lan_cham}').exists()
        if not assignment:
            return Response({'error': 'Bạn không được phân công chấm túi phách này.'}, status=status.HTTP_403_FORBIDDEN)
        if lan_cham not in (1, 2):
            return Response({'error': 'lan_cham chỉ được là 1 hoặc 2.'}, status=status.HTTP_400_BAD_REQUEST)
        reviewing = tui.trang_thai == 'ChoKhopDiem'
        if reviewing:
            from ..models import DoiSoatDiem
            allowed = set(DoiSoatDiem.objects.filter(
                ma_phach__tui_phach=tui, trang_thai='YeuCauRaSoat').values_list('ma_phach_id', flat=True))
            if not allowed or not isinstance(diem_data, list) or any(
                not isinstance(row, dict) or str(row.get('ma_phach')) not in allowed for row in diem_data
            ):
                return Response({'error': 'Chỉ được sửa mã phách có yêu cầu rà soát từ TKT.'}, status=409)
        elif tui.trang_thai != 'DangCham':
            return Response({'error': 'Túi phách không ở trạng thái đang chấm.'}, status=status.HTTP_409_CONFLICT)
        ky_thi = tui.ky_thi
        if ky_thi:
            config = CauHinhThoiGianDotThi.objects.filter(
                nam_hoc=ky_thi.nam_hoc, hoc_ky=ky_thi.hoc_ky, dot_thi=ky_thi.dot_thi or '',
            ).first()
            now = timezone.now()
            if config and config.tg_bat_dau_nhap and now < config.tg_bat_dau_nhap:
                return Response({'error': 'Chưa đến thời gian mở cổng nhập điểm.'}, status=status.HTTP_409_CONFLICT)
            if config and config.tg_khoa_cong_nhap and now > config.tg_khoa_cong_nhap:
                return Response({'error': 'Đã quá thời gian khóa cổng nhập điểm.'}, status=status.HTTP_409_CONFLICT)
        if not isinstance(diem_data, list) or not diem_data:
            return Response({'error': 'Danh sách điểm không được rỗng.'}, status=status.HTTP_400_BAD_REQUEST)
        score_ids = [str(row.get('ma_phach')) for row in diem_data if isinstance(row, dict)]
        if len(score_ids) != len(diem_data) or len(set(score_ids)) != len(score_ids):
            return Response({'error': 'Danh sách điểm có dữ liệu không hợp lệ hoặc mã phách bị lặp.'}, status=status.HTTP_400_BAD_REQUEST)

        validated = []
        for d in diem_data:
            if not isinstance(d, dict):
                return Response({'error': 'Dữ liệu điểm không hợp lệ.'}, status=status.HTTP_400_BAD_REQUEST)
            ma_phach_id = d.get('ma_phach')
            diem_so = d.get('diem')
            
            phach = MaPhach.objects.filter(ma_phach=ma_phach_id).first()
            if not phach or phach.tui_phach_id != tui.pk:
                return Response({'error': f'Mã phách không thuộc túi: {ma_phach_id}'}, status=status.HTTP_400_BAD_REQUEST)
            try:
                diem_so = Decimal(str(diem_so))
            except (InvalidOperation, TypeError, ValueError):
                return Response({'error': f'Điểm không hợp lệ: {ma_phach_id}'}, status=status.HTTP_400_BAD_REQUEST)
            if not diem_so.is_finite() or not 0 <= diem_so <= 10 or diem_so.as_tuple().exponent < -2:
                return Response({'error': f'Điểm phải trong khoảng 0 đến 10: {ma_phach_id}'}, status=status.HTTP_400_BAD_REQUEST)
            validated.append((phach, diem_so))
        if settings.FIREBASE_NATIVE_SCORES:
            if reviewing:
                original = dict(DiemThi.objects.filter(ma_phach_id__in=score_ids, lan_cham=lan_cham).values_list('ma_phach_id', 'can_bo_id'))
                if any(code not in original for code in score_ids):
                    return Response({'error': 'Thiếu điểm gốc để rà soát.'}, status=409)
                if any(original[code] != gv.pk for code in score_ids):
                    return Response({'error': 'Không thể sửa điểm của người chấm khác.'}, status=403)
            from ..services.firestore_scores import submit
            from ..services.firestore_attendance import AttendanceConflict, project
            from ..services.firebase_client import FirebaseConfigurationError
            from google.api_core.exceptions import GoogleAPICallError, RetryError
            try:
                event = submit(tui, gv, request.user, lan_cham, validated, reviewing=reviewing)
                project(event)
            except AttendanceConflict as exc:
                transaction.set_rollback(True)
                return Response({'error': str(exc)}, status=409)
            except (DatabaseError, FirebaseConfigurationError, GoogleAPICallError, RetryError, ValueError):
                transaction.set_rollback(True)
                return Response({'error': 'Chưa xác nhận được điểm trên Firestore. Vui lòng tải lại.'}, status=503)
            if not event['expected'] or event['submitted'] < event['expected']:
                return Response({'status': 'partial', 'message': f"Đã lưu {event['submitted']}/{event['expected']} điểm; túi chưa chuyển trạng thái."})
            return Response({'status': 'success', 'message': 'Nộp điểm thành công'}, status=201)
        for phach, diem_so in validated:
            if reviewing:
                previous = DiemThi.objects.select_for_update().filter(ma_phach=phach, lan_cham=lan_cham).first()
                if not previous:
                    transaction.set_rollback(True)
                    return Response({'error': 'Thiếu điểm gốc để rà soát.'}, status=409)
                if previous.can_bo_id != gv.pk:
                    transaction.set_rollback(True)
                    return Response({'error': 'Không thể sửa điểm của người chấm khác.'}, status=403)
                AuditLog.objects.create(actor=request.user, action=(
                    f'Rà soát {tui.pk}, mã {phach.pk}, lần {lan_cham}: {previous.diem} → {diem_so}'))
            DiemThi.objects.update_or_create(
                ma_phach=phach, lan_cham=lan_cham,
                defaults={'diem': diem_so, 'can_bo': gv, 'nguoi_nhap': request.user}
            )
        expected = tui.danh_sach_phach.count()
        submitted = DiemThi.objects.filter(ma_phach__tui_phach=tui, lan_cham=lan_cham).count()
        if expected == 0 or submitted < expected:
            return Response({'status': 'partial', 'message': f'Đã lưu {submitted}/{expected} điểm; túi chưa chuyển trạng thái.'}, status=status.HTTP_200_OK)
        if all(DiemThi.objects.filter(ma_phach__tui_phach=tui, lan_cham=lan).count() == expected for lan in (1, 2)):
            tui.trang_thai = 'ChoKhopDiem'
            tui.save(update_fields=['trang_thai', 'updated_at'])
        AuditLog.objects.create(actor=request.user, action=f'Nộp/cập nhật {len(validated)} điểm lần {lan_cham} cho túi {tui.pk}')

        return Response({'status': 'success', 'message': 'Nộp điểm thành công'}, status=status.HTTP_201_CREATED)


class DiemThanhPhanAPI(RoleAPIView):
    required_roles = ('gv',)

    def _get_context(self, request):
        gv = GiangVien.objects.filter(user=request.user).first()
        lop = LopHocPhan.objects.select_related('hoc_phan').filter(
            pk=request.query_params.get('lop_hp'), giang_vien=gv
        ).first() if gv else None
        return gv, lop

    def get(self, request):
        from decimal import Decimal, ROUND_HALF_UP
        gv = GiangVien.objects.filter(user=request.user).first()
        if not request.query_params.get('lop_hp'):
            if settings.FIREBASE_READS:
                permitted = set(LopHocPhan.objects.filter(giang_vien=gv).values_list('pk', flat=True)) if gv else set()
                classes = FirestoreRepository(LopHocPhan).list(filters={'giang_vien_id': gv.pk}) if gv else []
                subjects = {row['_source_pk']: row for row in FirestoreRepository(HocPhan).list()} if classes else {}
                return Response({'lop_hoc_phan': [{'id': row['_source_pk'], 'hoc_phan': subjects[row['hoc_phan_id']]['ten_hoc_phan'],
                                                  'hoc_ky': row['hoc_ky'], 'nam_hoc': row['nam_hoc']}
                                                 for row in sorted(classes, key=lambda item: (item['hoc_ky'], item['_source_pk'])) if row['_source_pk'] in permitted]})
            classes = LopHocPhan.objects.filter(giang_vien=gv).select_related('hoc_phan').order_by('hoc_ky', 'ma_lop_hp') if gv else []
            return Response({'lop_hoc_phan': [{'id': item.pk, 'hoc_phan': item.hoc_phan.ten_hoc_phan,
                                               'hoc_ky': item.hoc_ky, 'nam_hoc': item.nam_hoc}
                                              for item in classes]})
        _, lop = self._get_context(request)
        if not lop:
            return Response({'error': 'Không tìm thấy lớp học phần được phân công cho bạn.'}, status=status.HTTP_404_NOT_FOUND)
        if settings.FIREBASE_READS:
            book = GradeBook.from_firestore(lop, request.user)
            all_configs = book.configs
            students = book.enrollments
            from ..services.result_calc import firestore_grade_inputs
            attempts, scores = firestore_grade_inputs(lop, book.marks)
            changes = []
            history_repository = FirestoreRepository(LichSuDiemThanhPhan)
            marks = {mark.pk: mark for mark in book.marks}
            for row in history_repository.related('diem_thanh_phan_id', marks):
                change = model_from_record(LichSuDiemThanhPhan, row)
                change.diem_thanh_phan = marks[change.diem_thanh_phan_id]
                changes.append(change)
            changes.sort(key=lambda change: change.pk, reverse=True)
            users = FirestoreRepository(User).get_many(change.nguoi_sua_id for change in changes)
            for change in changes:
                change.nguoi_sua = model_from_record(User, users[change.nguoi_sua_id])
        else:
            all_configs = list(CauHinhDiemHocPhan.objects.filter(hoc_phan=lop.hoc_phan).order_by('id'))
            students = LopHocPhanSinhVien.objects.filter(lop_hp=lop).select_related('sinh_vien').order_by('sinh_vien_id')
            book = GradeBook(lop, request.user)
            changes = LichSuDiemThanhPhan.objects.filter(diem_thanh_phan__lop_hp=lop).select_related('diem_thanh_phan', 'nguoi_sua')
            attempts, scores = _grade_inputs(lop)
        selected = request.query_params.get('cau_hinh')
        component = next((item for item in all_configs if str(item.pk) == str(selected)), None) if selected else None
        if selected and not component:
            return Response({'error': 'Cột đánh giá không thuộc học phần của lớp.'}, status=status.HTTP_400_BAD_REQUEST)
        totals = book.totals
        history = {}
        for change in changes:
            mark = change.diem_thanh_phan
            history.setdefault(mark.sinh_vien_id, {}).setdefault(str(mark.cau_hinh_id), []).append({
                'cu': str(change.diem_cu) if change.diem_cu is not None else None,
                'moi': str(change.diem_moi), 'luc': change.thoi_diem,
                'boi': change.nguoi_sua.full_name or change.nguoi_sua.username,
            })
        from ..services.eligibility import resolve, resolve_firestore
        admitted, _, eligibility_block = resolve_firestore(lop, book) if settings.FIREBASE_READS else resolve(lop)
        output = []
        for enrollment in students:
            student = enrollment.sinh_vien
            exam_grade, exam_state, exam_rows = _resolved_exam_grade(attempts.get(student.pk, []))
            student_rule = normalize_regulation_code(student.ma_quy_che_dao_tao)
            configs = [cfg for cfg in all_configs if normalize_regulation_code(cfg.ma_quy_che_dao_tao) == student_rule]
            values = {}
            for cfg in configs:
                if cfg.loai_diem == 'ThanhPhan':
                    score = scores.get((student.pk, cfg.pk))
                else:
                    score = exam_grade
                values[str(cfg.pk)] = str(score) if score is not None else None
            rule_mismatch = not configs
            selected_rule_mismatch = bool(component and normalize_regulation_code(component.ma_quy_che_dao_tao) != student_rule)
            total = None
            if (configs and exam_grade is not None and sum(cfg.trong_so for cfg in configs) == 100
                    and sum(cfg.loai_diem == 'CuoiKy' for cfg in configs) == 1
                    and all(cfg.thang_diem_toi_da > 0 and values[str(cfg.pk)] is not None for cfg in configs)):
                total = sum((Decimal(values[str(cfg.pk)]) * Decimal('10') / cfg.thang_diem_toi_da * cfg.trong_so / Decimal('100') for cfg in configs), Decimal('0'))
                total = str(total.quantize(Decimal('0.01'), rounding=ROUND_HALF_UP))
            saved = totals.get(student.pk)
            output.append({'ma_sinh_vien': student.pk, 'ho_ten': student.ho_ten,
                           'du_dieu_kien_thi': enrollment.is_eligible if admitted is None else (
                               None if eligibility_block else student.pk in admitted),
                           'lich_su': history.get(student.pk, {}).get(str(selected), []),
                           'lich_su_cot': history.get(student.pk, {}),
                           'trang_thai_tong_ket': saved.trang_thai if saved else None,
                           'can_tong_hop_lai': bool(saved and saved.chi_tiet_tinh_diem.get('can_tong_hop_lai')),
                           'diem': values, 'diem_hoc_phan_tam_tinh': total,
                           'ma_quy_che_dao_tao': student.ma_quy_che_dao_tao,
                           'ma_quy_che_dao_tao_chuan': student_rule,
                           'can_doi_chieu_quy_che': rule_mismatch,
                           'sai_quy_che_cot_dang_chon': selected_rule_mismatch,
                           'trang_thai_diem_cuoi_ky': {'VangKhongDuocChapNhan': '0 - đã có quyết định từ chối lý do vắng',
                               'ChoXetLyDo': 'Chờ xét lý do/đợt đánh giá khác',
                               'DaCoDiem': 'Đã có điểm cuối kỳ', 'ChuaCoDiem': 'Chưa có dữ liệu điểm cuối kỳ'}.get(exam_state)})
        return Response({'bang_diem': book.status(), 'lop_hp': lop.pk, 'hoc_phan': lop.hoc_phan.ten_hoc_phan,
                         'cau_hinh': [{'id': c.pk, 'ten_cot_diem': c.ten_cot_diem,
                                       'trong_so': str(c.trong_so), 'loai_diem': c.loai_diem,
                                       'ma_quy_che_dao_tao': c.ma_quy_che_dao_tao,
                                       'ma_quy_che_dao_tao_chuan': normalize_regulation_code(c.ma_quy_che_dao_tao),
                                       'thang_diem_toi_da': str(c.thang_diem_toi_da),
                                       'so_chu_so_thap_phan': c.so_chu_so_thap_phan,
                                       'danh_gia_tu_xa': c.danh_gia_tu_xa,
                                       'cho_phep_nhap': c.loai_diem == 'ThanhPhan' and book.open_column(c),
                                       'mo_cong': c.thoi_gian_mo_cong, 'khoa_cong': c.thoi_gian_khoa_cong}
                                      for c in all_configs],
                         'sinh_vien': output,
                         'ghi_chu': 'Điểm học phần tạm tính chỉ hiển thị khi có đủ cột điểm và xác định duy nhất một điểm thi cuối kỳ; đây chưa phải điểm chính thức đã duyệt.'}, headers={'Cache-Control':'private, no-store'})

    @transaction.atomic
    def post(self, request):
        body = request.data
        if not isinstance(body, dict) or not isinstance(body.get('diem_data'), list):
            return Response({'error': 'Danh sách điểm không hợp lệ.'}, status=400)
        lop = LopHocPhan.objects.select_for_update().filter(
            pk=body.get('lop_hp'), giang_vien__user=request.user).first()
        if not lop:
            return Response({'error': 'Không tìm thấy lớp được phân công.'}, status=404)
        book = GradeBook(lop, request.user, locking=True)
        key = str(body.get('cau_hinh', ''))
        if key not in book.columns:
            if key.isdigit() and key.isascii() and len(key) <= 18 and CauHinhDiemHocPhan.objects.filter(
                    pk=key, hoc_phan=lop.hoc_phan, loai_diem='CuoiKy').exists():
                return Response({'error': 'Điểm cuối kỳ lấy từ quy trình chấm thi.'}, status=409)
            return Response({'error': 'Cột không thuộc học phần.'}, status=400)
        cells = [{**row, 'cau_hinh': key} if isinstance(row, dict) else row for row in body['diem_data']]
        try:
            if settings.FIREBASE_NATIVE_COMPONENT_GRADES:
                from ..models import ComponentSheet, LichSuDiemThanhPhan
                from .views_common import apply_native_plan

                def _tracked():
                    specs = [
                        (ComponentSheet, {'course_id': lop.pk}),
                        (DiemThanhPhan, {'lop_hp_id': lop.pk}),
                    ]
                    for mid in DiemThanhPhan.objects.filter(lop_hp_id=lop.pk).values_list('pk', flat=True):
                        specs.append((LichSuDiemThanhPhan, {'diem_thanh_phan_id': mid}))
                    specs.append((BangDiemHocPhan, {'lop_hp_id': lop.pk}))
                    return specs

                _, payload = apply_native_plan(
                    'component_grade_legacy',
                    request.user,
                    tracked=_tracked,
                    execute=lambda: GradeBook(lop, request.user, locking=True).write(cells, legacy=True),
                )
                return Response(payload)
            return Response(book.write(cells, legacy=True))
        except GradeError as exc:
            transaction.set_rollback(True)
            return Response({'error': str(exc)}, status=exc.status)


class ChotDiemHocPhanAPI(RoleAPIView):
    required_roles = ('gv',)

    @transaction.atomic
    def post(self, request):
        gv = GiangVien.objects.filter(user=request.user).first()
        lop = LopHocPhan.objects.select_for_update().select_related('hoc_phan').filter(
            pk=request.data.get('lop_hp'), giang_vien=gv
        ).first() if gv else None
        if not lop:
            return Response({'error': 'Không tìm thấy lớp học phần được phân công cho bạn.'}, status=status.HTTP_404_NOT_FOUND)
        configs = list(CauHinhDiemHocPhan.objects.filter(hoc_phan=lop.hoc_phan).order_by('id'))
        if not configs:
            return Response({'error': 'Học phần chưa có cấu hình đánh giá.'}, status=status.HTTP_409_CONFLICT)
        book = GradeBook(lop, request.user, locking=True)
        if 'version' in request.data and request.data['version'] != book.version():
            return Response({'error': 'Bảng điểm đã thay đổi. Hãy tải lại.'}, status=409)
        if book.columns and (not book.sheet.sealed_at or book.pending):
            return Response({'error': 'Cần chốt điểm thành phần và xử lý yêu cầu mở khóa trước khi trình.'}, status=409)
        configs_by_rule = {}
        for config in configs:
            configs_by_rule.setdefault(normalize_regulation_code(config.ma_quy_che_dao_tao), []).append(config)
        enrollments = list(LopHocPhanSinhVien.objects.select_for_update().filter(lop_hp=lop).select_related('sinh_vien').order_by('sinh_vien_id'))
        if not enrollments:
            return Response({'error': 'Lớp học phần chưa có sinh viên ghi danh.'}, status=status.HTTP_409_CONFLICT)
        approved_ids = set(BangDiemHocPhan.objects.select_for_update().filter(
            lop_hp=lop, trang_thai='DaDuyet').values_list('sinh_vien_id', flat=True))
        from ..services.catalog import eligible_enrollments
        eligible, _, block = eligible_enrollments(lop, with_review=True)
        if block:
            return Response({'error': block}, status=409)
        admitted = set(eligible.values_list('sinh_vien_id', flat=True))
        excluded = 0
        prepared = []
        attempts, scores = _grade_inputs(lop)
        used_rules = set()
        for enrollment in enrollments:
            student = enrollment.sinh_vien
            if student.pk in approved_ids:
                continue
            if student.pk not in admitted:
                if attempts.get(student.pk) or student.pk in book.totals:
                    return Response({'error': f'{student.pk} không đủ điều kiện nhưng đã có lượt thi hoặc bảng điểm. Cần đối chiếu.'}, status=409)
                excluded += 1
                continue
            rule_code = normalize_regulation_code(student.ma_quy_che_dao_tao)
            student_configs = configs_by_rule.get(rule_code, [])
            try:
                prepared.append(calculate(student, lop, rule_code, student_configs, attempts, scores))
            except GradeError as exc:
                return Response({'error': str(exc)}, status=exc.status)
            used_rules.add(rule_code)
        if not prepared:
            if excluded:
                return Response({'error': f'Không còn điểm cần trình. Có {excluded} sinh viên không đủ điều kiện dự thi.'}, status=409)
            return Response({'error': 'Tất cả điểm học phần của lớp đã được phê duyệt.'}, status=409)
        def _commit_totals():
            for student, score, classification, snapshot in prepared:
                row, _ = BangDiemHocPhan.objects.update_or_create(
                    lop_hp=lop, sinh_vien=student,
                    defaults={'diem_tong_ket': score, 'xep_loai_diem': classification, 'chi_tiet_tinh_diem': snapshot,
                              'ma_quy_che_dao_tao': snapshot['ma_quy_che_dao_tao'],
                              'trang_thai': 'ChoDuyet', 'nguoi_tong_hop': request.user,
                              'ngay_tong_hop': timezone.now(), 'nguoi_duyet': None, 'ngay_duyet': None}
                )
                record(row, 'Trình duyệt', request.user)
            AuditLog.objects.create(actor=request.user, action=f'Tổng hợp {len(prepared)} điểm học phần lớp {lop.pk}, không trình {excluded} lượt không đủ điều kiện, theo {", ".join(sorted(used_rules))}, chờ phê duyệt')
            return {'status': 'success', 'updated': len(prepared), 'da_duyet': len(enrollments) - len(prepared) - excluded, 'khong_du_dieu_kien': excluded, 'ma_quy_che_dao_tao': sorted(used_rules), 'trang_thai': 'ChoDuyet'}

        if settings.FIREBASE_NATIVE_COMPONENT_GRADES:
            from ..models import GradeVersion
            from .views_common import apply_native_plan

            def _tracked():
                specs = [(BangDiemHocPhan, {'lop_hp_id': lop.pk})]
                for tid in BangDiemHocPhan.objects.filter(lop_hp_id=lop.pk).values_list('pk', flat=True):
                    specs.append((GradeVersion, {'total_id': tid}))
                return specs

            _, payload = apply_native_plan(
                'course_total_submit',
                request.user,
                tracked=_tracked,
                execute=_commit_totals,
            )
            return Response(payload)
        return Response(_commit_totals())


class XacNhanCoiThiAPI(RoleAPIView):
    required_roles = ('gv',)

    @transaction.atomic
    def post(self, request, pk, *args, **kwargs):
        if settings.FIREBASE_NATIVE_INVIGILATION and connection.vendor == 'sqlite':
            with connection.cursor() as cursor:
                cursor.execute('UPDATE khaothi_app_phancongcoithi SET id=id WHERE 0')
        assignment = PhanCongCoiThi.objects.select_for_update().filter(pk=pk, trang_thai='HieuLuc').first()
        gv = GiangVien.objects.filter(user=request.user).first()
        if not assignment:
            return Response({'error': 'Không tìm thấy phân công coi thi.'}, status=status.HTTP_404_NOT_FOUND)
        if not gv or assignment.can_bo_id != gv.pk:
            return Response({'error': 'Bạn không được xác nhận phân công của người khác.'}, status=status.HTTP_403_FORBIDDEN)
        if assignment.is_confirmed:
            return Response({'error': 'Phân công đã được xác nhận.'}, status=status.HTTP_409_CONFLICT)
        if settings.FIREBASE_NATIVE_INVIGILATION:
            from ..services.firestore_invigilation import confirm, project_confirmation, ConfirmationConflict
            from google.api_core.exceptions import GoogleAPICallError, RetryError
            from ..services.firebase_client import FirebaseConfigurationError
            try:
                project_confirmation(confirm(assignment, request.user))
            except ConfirmationConflict as exc:
                transaction.set_rollback(True)
                return Response({'error': str(exc)}, status=409)
            except (GoogleAPICallError, RetryError, FirebaseConfigurationError, DatabaseError, ValueError):
                transaction.set_rollback(True)
                return Response({'error': 'Chưa xác nhận được phân công. Vui lòng gửi lại.'}, status=503)
            return Response({'status': 'success', 'id': assignment.pk})
        assignment.is_confirmed = True
        assignment.ngay_xac_nhan = timezone.now()
        assignment.save(update_fields=['is_confirmed', 'ngay_xac_nhan', 'updated_at'])
        AuditLog.objects.create(actor=request.user, action=f'Xác nhận phân công coi thi {assignment.pk}')
        return Response({'status': 'success', 'id': assignment.pk})
