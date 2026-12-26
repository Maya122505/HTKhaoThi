from ..models import TuiPhach, PhongThi, MaPhach, PhieuGiaoNhan, User, DonPhucKhao, SinhVien, LichThi, HocPhan, DanhSachThiSinh, TuiBaiThi, ChiTietGiaoNhan, DiemThi, DoiSoatDiem, CauHinhThoiGianDotThi
from django.db import transaction, models
from django.utils import timezone
from decimal import Decimal, InvalidOperation
from ..forms.forms_tkt import PhieuGiaoNhanForm
from .faculty_scope import faculty_scope
from .appeal_source import appeal_faculty_scope, appeal_student_search


class PhucKhaoService:
    """Nghiệp vụ phúc khảo và cửa sổ thời gian theo kỳ thi."""

    @staticmethod
    def _time_config_for_exam(lich_thi):
        if not lich_thi or not lich_thi.ky_thi_id:
            return None
        ky_thi = lich_thi.ky_thi
        return CauHinhThoiGianDotThi.objects.filter(
            nam_hoc=ky_thi.nam_hoc,
            hoc_ky=ky_thi.hoc_ky,
            dot_thi=ky_thi.dot_thi or '',
        ).first()

    @staticmethod
    def lay_danh_sach_don(trang_thai=None, search=None):
        queryset = DonPhucKhao.objects.select_related(
            'sinh_vien', 'ma_phach__thi_sinh__sinh_vien', 'ma_phach__thi_sinh__lich_thi__lop_hp__hoc_phan',
            'ma_phach__tui_phach__hoc_phan', 'lich_thi__lop_hp__hoc_phan',
            'lich_thi__ca_thi__ky_thi', 'hoc_phan', 'nguoi_duyet'
        ).prefetch_related('giao_nhan_chi_tiet__phieu').order_by('-ngay_tao')
        if trang_thai:
            queryset = queryset.filter(trang_thai=trang_thai)
        if search:
            queryset = queryset.filter(
                models.Q(ma_don__icontains=search) |
                appeal_student_search(search) |
                models.Q(ma_phach__ma_phach__icontains=search)
            )
        return queryset

    @staticmethod
    @transaction.atomic
    def tao_don_phuc_khao(actor, data):
        from ..models import SuKienCongSinhVien, AuditLog
        from django.conf import settings
        from django.utils.dateparse import parse_datetime
        import uuid

        if settings.FIREBASE_NATIVE_APPEALS:
            from .firestore_scores import lock_writer
            lock_writer()
        event = None
        now = timezone.now()
        if 'ma_su_kien' in data:
            if set(data) != {'ma_su_kien'} or not isinstance(data['ma_su_kien'], str):
                raise ValueError('Chỉ gửi mã sự kiện khi tiếp nhận từ cổng sinh viên.')
            event = SuKienCongSinhVien.objects.select_for_update().filter(pk=data['ma_su_kien']).first()
            if not event:
                from django.conf import settings
                if settings.FIREBASE_NATIVE_PORTAL:
                    from .firestore_repository import FirestoreRepository
                    from .firestore_portal import materialize_event
                    stored = FirestoreRepository(SuKienCongSinhVien).get(data['ma_su_kien'])
                    if stored:
                        event = materialize_event(data['ma_su_kien'], stored)
            if not event or event.loai_thao_tac != 'DangKyPhucKhao':
                raise ValueError('Không tìm thấy bản tin đăng ký phúc khảo phù hợp.')
            existing = DonPhucKhao.objects.filter(su_kien=event).first()
            if existing:
                return existing, False
            student, exam = event.ma_sinh_vien, event.ma_lich_thi
            submitted, reason = event.thoi_diem, event.noi_dung
            key = 'PK-' + uuid.uuid4().hex
        else:
            allowed = {'ma_don', 'ma_sinh_vien', 'ma_lich_thi', 'ly_do', 'thoi_diem_nop'}
            if set(data) - allowed or any(not isinstance(v, str) for v in data.values()):
                raise ValueError('Chỉ nhập dữ liệu hồ sơ nguồn. Điểm gốc và mã phách được tra cứu tự động.')
            key = data.get('ma_don', '').strip()
            if not key or len(key) > 50 or '/' in key or '\\' in key or key in ('.','..') or not key.isprintable():
                raise ValueError('Mã đơn tối đa 50 ký tự, gồm chữ, số, dấu cách, chấm, gạch ngang hoặc gạch dưới.')
            student = data.get('ma_sinh_vien', '').strip()
            exam = data.get('ma_lich_thi', '').strip()
            reason = data.get('ly_do', '').strip()
            submitted = parse_datetime(data.get('thoi_diem_nop', ''))
            if not submitted or timezone.is_naive(submitted):
                raise ValueError('Cần thời điểm nộp trên hồ sơ nguồn kèm múi giờ.')
        if not exam or not student or not reason or len(reason) > 4000:
            raise ValueError('Cần mã sinh viên, lịch thi và lý do phúc khảo tối đa 4000 ký tự.')
        row = DanhSachThiSinh.objects.select_for_update().filter(
            sinh_vien_id=student, lich_thi_id=exam).first()
        if not row or not row.lich_thi.lop_hp_id or not row.ngay_hoi_phach or row.diem_cuoi_cung is None:
            raise ValueError('Không tìm thấy bài thi đã hồi phách của sinh viên trong lịch này.')
        code = MaPhach.objects.select_related('tui_phach').filter(thi_sinh=row).first()
        if not code or code.tui_phach.hoc_phan_id != row.lich_thi.lop_hp.hoc_phan_id or (
                code.tui_phach.ky_thi_id and code.tui_phach.ky_thi_id != row.lich_thi.ky_thi_id):
            raise ValueError('Mã phách không khớp học phần hoặc kỳ thi.')
        published = code.tui_phach.ngay_cong_bo_diem
        if not published or submitted < published or submitted > now:
            raise ValueError('Thời điểm nộp phải từ lúc công bố điểm đến thời điểm hiện tại.')
        config = PhucKhaoService._time_config_for_exam(row.lich_thi)
        if config and config.tg_mo_nhan_don_pk and submitted < config.tg_mo_nhan_don_pk:
            raise ValueError('Hồ sơ nộp trước thời gian nhận đơn phúc khảo.')
        if config and config.tg_khoa_nhan_don_pk and submitted > config.tg_khoa_nhan_don_pk:
            raise ValueError('Hồ sơ nộp sau thời gian nhận đơn phúc khảo.')
        if DonPhucKhao.objects.filter(models.Q(ma_phach=code) | models.Q(ma_phach__thi_sinh=row) |
                models.Q(lich_thi_id=exam, sinh_vien_id=student)).exists():
            raise ValueError('Bài thi đã có đơn phúc khảo.')
        if settings.FIREBASE_NATIVE_APPEALS:
            from .firestore_appeals import intake
            from .firestore_attendance import project
            candidate = DonPhucKhao(pk=key, ma_phach=code, requires_custody=True, su_kien=event,
                diem_goc=row.diem_cuoi_cung, ly_do=reason, nguoi_tiep_nhan=actor,
                thoi_diem_nop=submitted, trang_thai='ChoXuLy')
            project(intake(candidate, actor, row))
            return DonPhucKhao.objects.get(pk=key), True
        don, created = DonPhucKhao.objects.get_or_create(pk=key, defaults={
            'sinh_vien_id': student, 'lich_thi_id': exam, 'hoc_phan': row.lich_thi.lop_hp.hoc_phan,
            'ma_phach': code, 'requires_custody': True, 'su_kien': event,
            'diem_goc': row.diem_cuoi_cung, 'ly_do': reason, 'nguoi_tiep_nhan': actor,
            'thoi_diem_nop': submitted, 'trang_thai': 'ChoXuLy'})
        if not created:
            raise ValueError('Mã đơn phúc khảo đã tồn tại.')
        AuditLog.objects.create(actor=actor, action=f'Tiếp nhận phúc khảo {don.pk} cho lịch {exam}')
        return don, True

    @staticmethod
    @transaction.atomic
    def luu_diem_phuc_khao(ma_don, diem_1=None, diem_2=None, diem_cuoi=None, file_bien_ban=None, trang_thai="DaXuLy", actor=None, **kwargs):
        from django.conf import settings
        if settings.FIREBASE_NATIVE_APPEALS:
            from .firestore_scores import lock_writer
            lock_writer()
        don = DonPhucKhao.objects.select_for_update().get(ma_don=ma_don)
        if don.trang_thai not in ('DangXuLy', 'DaXuLy'):
            raise ValueError('Chỉ nhập điểm khi đơn đang xử lý hoặc chờ duyệt.')
        if don.requires_custody:
            if not don.ngay_rut_bai or not don.nguoi_cham_phuc_khao_id or not don.giao_nhan_chi_tiet.filter(
                    phieu__loai_phieu='TKT_TO_DVCM_PHUC_KHAO', phieu__trang_thai='DaHoanTat').exists():
                raise ValueError('Cần rút bài, phân công giám khảo và ĐVCM xác nhận nhận bài trước khi ghi điểm.')
            if don.giao_nhan_chi_tiet.filter(phieu__loai_phieu='DVCM_TO_TKT_PHUC_KHAO').exclude(phieu__trang_thai='DaHuy').exists():
                raise ValueError('Đã lập phiếu trả bài. Không thể sửa kết quả đã bàn giao.')
        if all(v is None for v in (diem_1, diem_2, diem_cuoi)):
            raise ValueError('Cần nhập ít nhất một điểm phúc khảo.')
        config = PhucKhaoService._time_config_for_exam(don.effective_lich_thi)
        if config and config.han_chot_cham_pk and timezone.now() > config.han_chot_cham_pk:
            raise ValueError('Đã quá hạn chốt chấm phúc khảo.')
        for value in (diem_1, diem_2, diem_cuoi):
            if value is not None:
                try:
                    number = Decimal(str(value))
                    if not number.is_finite() or number < 0 or number > 10 or number.as_tuple().exponent < -2:
                        raise ValueError('Điểm phải từ 0 đến 10, tối đa hai chữ số thập phân.')
                except InvalidOperation:
                    raise ValueError('Điểm không hợp lệ.')
        if diem_1 is not None:
            don.diem_phuc_khao_1 = diem_1
        if diem_2 is not None:
            don.diem_phuc_khao_2 = diem_2
        if diem_cuoi is not None:
            don.diem_phuc_khao_cuoi = diem_cuoi
        if file_bien_ban is not None:
            don.file_bien_ban = file_bien_ban
        if trang_thai != 'DaXuLy':
            raise ValueError('Trạng thái yêu cầu không hợp lệ.')
        don.trang_thai = 'DaXuLy' if don.diem_phuc_khao_cuoi is not None else 'DangXuLy'
        if settings.FIREBASE_NATIVE_APPEALS:
            from .firestore_appeals import grade
            from .firestore_attendance import project
            if actor is None:
                raise ValueError('Thiếu người ghi điểm phúc khảo.')
            project(grade(don, actor))
            return DonPhucKhao.objects.get(pk=ma_don)
        don.save()
        return don

    @staticmethod
    @transaction.atomic
    def phe_duyet_phuc_khao(ma_don, nguoi_duyet_user=None):
        don = DonPhucKhao.objects.select_for_update().get(ma_don=ma_don)
        if don.trang_thai != 'DaXuLy' or not don.ma_phach_id or don.diem_phuc_khao_cuoi is None:
            raise ValueError('Đơn cần có mã phách và điểm cuối trước khi phê duyệt.')
        if don.requires_custody and not don.giao_nhan_chi_tiet.filter(
                phieu__loai_phieu='DVCM_TO_TKT_PHUC_KHAO', phieu__trang_thai='DaHoanTat').exists():
            raise ValueError(f'Đơn {don.pk} chưa được TKT xác nhận nhận lại bài.')
        if don.ma_phach.thi_sinh_id:
            row = DanhSachThiSinh.objects.select_for_update().get(pk=don.ma_phach.thi_sinh_id)
            if (row.sinh_vien_id != don.effective_sinh_vien_id or row.lich_thi_id != don.effective_lich_thi_id
                    or (don.diem_goc is not None and row.diem_cuoi_cung != don.diem_goc)):
                raise ValueError(f'Đơn {don.pk} không khớp bài thi hoặc điểm gốc đã thay đổi.')
            if not row.ngay_hoi_phach:
                raise ValueError('Bài thi chưa hồi phách.')
            if row.diem_cuoi_cung != don.diem_phuc_khao_cuoi:
                from ..models import BangDiemHocPhan
                totals = BangDiemHocPhan.objects.select_for_update().filter(
                    lop_hp_id=row.lich_thi.lop_hp_id, sinh_vien_id=row.sinh_vien_id)
                from .results import after_appeal
                row.diem_cuoi_cung = don.diem_phuc_khao_cuoi
                row.save(update_fields=['diem_cuoi_cung'])
                for total in totals:
                    after_appeal(total, don, nguoi_duyet_user)
        elif don.requires_custody:
            raise ValueError('Mã phách thiếu liên kết bài thi.')
        don.trang_thai = "DaPheDuyet"
        if nguoi_duyet_user:
            don.nguoi_duyet = nguoi_duyet_user
        don.ngay_duyet = timezone.now()
        don.save()

        # Đồng bộ điểm phúc khảo cuối vào thí sinh nếu có
        if don.ma_phach and don.diem_phuc_khao_cuoi is not None:
            doi_soat, _ = DoiSoatDiem.objects.get_or_create(ma_phach=don.ma_phach)
            doi_soat.diem_cuoi_cung = don.diem_phuc_khao_cuoi
            doi_soat.nguoi_doi_soat = nguoi_duyet_user
            doi_soat.ngay_doi_soat = timezone.now()
            doi_soat.trang_thai = 'DaPhucKhao'
            doi_soat.save()

        return don

class TuiPhachTKTService:
    """
    Service layer để xử lý các nghiệp vụ phức tạp liên quan đến Túi phách
    do Tổ Khảo thí thực hiện.
    """

    @staticmethod
    @transaction.atomic
    def ghep_phong_thanh_tui_phach(danh_sach_ma_phong: list[str]) -> list[TuiPhach]:
        """
        Nghiệp vụ gom các phòng thi thành các túi phách.
        """
        if not danh_sach_ma_phong:
            raise ValueError('Phải chọn ít nhất một phòng thi.')
        sources = list(TuiBaiThi.objects.select_related('lich_thi__lop_hp__hoc_phan', 'lich_thi__ca_thi__ky_thi', 'lich_thi__phong_thi').filter(
            lich_thi__phong_thi__ma_phong__in=danh_sach_ma_phong,
            trang_thai='DaThuHoi', lich_thi__trang_thai_bai_thi='DaChotCa',
        ))
        if not sources:
            raise ValueError('Không có túi bài thi đủ điều kiện làm phách cho các phòng đã chọn.')
        created = []
        for source in sources:
            lich = source.lich_thi
            ma_tui = f'TP-{lich.ma_lich_thi}'
            tui, _ = TuiPhach.objects.get_or_create(
                ma_tui=ma_tui,
                defaults={'hoc_phan': lich.lop_hp.hoc_phan, 'ky_thi': lich.ky_thi, 'so_luong_bai': source.so_luong_bai}
            )
            for student in lich.danh_sach_thi_sinh.all():
                MaPhach.objects.get_or_create(ma_phach=f'{ma_tui}-P{student.pk:05d}', tui_phach=tui, thi_sinh=student)
            source.trang_thai = 'DaLamPhach'
            source.save(update_fields=['trang_thai', 'updated_at'])
            lich.trang_thai_bai_thi = 'DaLamPhach'
            lich.save(update_fields=['trang_thai_bai_thi', 'updated_at'])
            created.append(tui)
        return created

    @staticmethod
    def huy_tui_phach(ma_tui_phach: str):
        """
        Hủy một túi phách, hoàn trả các phòng thi về trạng thái ban đầu.
        """
        tui = TuiPhach.objects.filter(ma_tui=ma_tui_phach).first()
        if not tui:
            raise ValueError('Không tìm thấy túi phách.')
        if tui.trang_thai not in {'MoiTao', 'DaGiaoDVCM'}:
            raise ValueError('Chỉ được hủy túi phách chưa chấm.')
        # MaPhach liên kết tới thí sinh; lấy lịch trước khi xóa túi.
        lich_ids = list(DanhSachThiSinh.objects.filter(ma_phach__tui_phach=tui).values_list('lich_thi_id', flat=True))
        tui.delete()
        TuiBaiThi.objects.filter(lich_thi_id__in=lich_ids, trang_thai='DaLamPhach').update(trang_thai='DaThuHoi', updated_at=timezone.now())
        LichThi.objects.filter(pk__in=lich_ids, trang_thai_bai_thi='DaLamPhach').update(trang_thai_bai_thi='DaChotCa', updated_at=timezone.now())
        return True

class DoiSoatTKTService:
    """
    Service layer cho các nghiệp vụ đối soát, so khớp của TKT.
    """

    @staticmethod
    @transaction.atomic
    def doi_soat_diem_lan_2(ma_lop_thi: str, du_lieu_diem: dict) -> dict:
        """
        Đối soát điểm nhập lần 2 theo SBD.
        """
        tui = TuiPhach.objects.select_for_update().filter(ma_tui=ma_lop_thi).first()
        if not tui:
            raise ValueError('Không tìm thấy túi phách.')
        if tui.trang_thai != 'ChoKhopDiem':
            raise ValueError('Túi phách chưa ở trạng thái chờ khớp điểm.')
        result = {'matched': 0, 'mismatched': 0, 'missing': 0}
        for mp in tui.danh_sach_phach.all():
            values = du_lieu_diem.get(mp.ma_phach)
            if values is None:
                result['missing'] += 1
                continue
            if isinstance(values, dict):
                d1, d2 = values.get('lan_1'), values.get('lan_2')
            else:
                raise ValueError(f'Dữ liệu điểm của {mp.ma_phach} không hợp lệ.')
            if d1 is None or d2 is None:
                result['missing'] += 1
                continue
            d1, d2 = float(d1), float(d2)
            if not 0 <= d1 <= 10 or not 0 <= d2 <= 10:
                raise ValueError(f'Điểm của {mp.ma_phach} phải trong khoảng 0 đến 10.')
            saved = {x.lan_cham: float(x.diem) for x in DiemThi.objects.filter(ma_phach=mp, lan_cham__in=[1, 2], diem__isnull=False)}
            if saved.get(1) != d1 or saved.get(2) != d2:
                raise ValueError(f'Điểm đối soát của {mp.ma_phach} không khớp điểm đã nộp.')
            ds, _ = DoiSoatDiem.objects.update_or_create(
                ma_phach=mp,
                defaults={'trang_thai': 'Khop' if d1 == d2 else 'Lech'}
            )
            result['matched' if d1 == d2 else 'mismatched'] += 1
        if result['missing']:
            raise ValueError(f'Chưa đủ điểm cho {result["missing"]} bài.')
        tui.trang_thai = 'DaKhopDiem' if result['mismatched'] == 0 else 'ChoKhopDiem'
        tui.save(update_fields=['trang_thai', 'updated_at'])
        return result

    @staticmethod
    @transaction.atomic
    def khop_phach_tu_dong(ma_tui_phach: str) -> bool:
        """
        Thực hiện giải mã, khớp mã phách với thông tin sinh viên.
        """
        tui = TuiPhach.objects.filter(ma_tui=ma_tui_phach).first()
        if not tui:
            raise ValueError('Không tìm thấy túi phách.')
        if tui.trang_thai not in {'ChoKhopDiem', 'DaKhopDiem'}:
            raise ValueError('Túi phách chưa sẵn sàng để khớp điểm.')
        phachs = list(tui.danh_sach_phach.select_related('doi_soat').prefetch_related('diem_thi'))
        if not phachs or any(not hasattr(mp, 'doi_soat') for mp in phachs):
            raise ValueError('Túi phách chưa có đủ dữ liệu đối soát.')
        if any(mp.doi_soat.trang_thai != 'Khop' for mp in phachs):
            return False
        for mp in phachs:
            ds = mp.doi_soat
            if mp.doi_soat.diem_lan_1 is None or mp.doi_soat.diem_lan_1 != mp.doi_soat.diem_lan_2:
                raise ValueError('Điểm nguồn thiếu hoặc đã thay đổi. Cần chạy lại đối soát.')
            ds.diem_cuoi_cung = ds.diem_lan_1
            ds.trang_thai = 'DaDoiSoat'
            ds.ngay_doi_soat = timezone.now()
            ds.save()
        tui.trang_thai = 'DaDoiChieu'
        tui.save(update_fields=['trang_thai', 'updated_at'])
        return True

    @staticmethod
    @transaction.atomic
    def hoi_phach(ma_tui_phach: str, nguoi_thuc_hien: User):
        tui = TuiPhach.objects.select_for_update().get(ma_tui=ma_tui_phach)
        stage = score_stage(tui, restored_bag(tui))
        if stage not in ('DaDoiChieu', 'KhoaDaPheDuyet', 'DaDuyetBangDiem'):
            raise ValueError('Chỉ được hồi phách sau khi túi đã đối chiếu hợp lệ.')
        maps = list(MaPhach.objects.select_related('thi_sinh', 'doi_soat').filter(tui_phach=tui))
        if not maps or any(not item.thi_sinh_id for item in maps):
            raise ValueError('Túi phách thiếu liên kết thí sinh.')
        if any(item.thi_sinh.ngay_hoi_phach for item in maps):
            raise ValueError('Túi đã hồi phách. Không thể ghi đè điểm đã lưu.')
        problem = reconciliation_problem(tui, maps)
        if problem:
            raise ValueError(problem)
        now = timezone.now()
        updated = 0
        for item in maps:
            final = item.doi_soat.diem_cuoi_cung
            DanhSachThiSinh.objects.filter(pk=item.thi_sinh_id).update(
                diem_cuoi_cung=final, ngay_hoi_phach=now, nguoi_hoi_phach=nguoi_thuc_hien
            )
            updated += 1
        # Preserve faculty / department approval when matching identities later.
        tui.trang_thai = 'DaKhoa' if stage == 'DaDoiChieu' else stage
        tui.save(update_fields=['trang_thai', 'updated_at'])
        return {'status': 'success', 'updated': updated}

class GiaoNhanTKTService:
    """
    Service layer cho quy trình giao nhận của TKT.
    """

    @staticmethod
    @transaction.atomic
    def tao_phieu_giao_nhan(nguoi_giao: User, data: dict, files: dict) -> PhieuGiaoNhan:
        """
        Tạo một phiếu giao nhận mới từ TKT, bao gồm cả xử lý file upload.
        """
        from django.conf import settings
        from django.db import connection
        if settings.FIREBASE_NATIVE_HANDOVER and connection.vendor == 'sqlite':
            with connection.cursor() as cursor:
                cursor.execute('UPDATE khaothi_app_phieugiaonhan SET ma_phieu=ma_phieu WHERE 0')
        data['nguoi_giao'] = nguoi_giao.id
        data['trang_thai'] = 'ChoXacNhan'
        data['log_xac_nhan'] = ''
        if 'ma_phieu' not in data:
             import uuid
             data['ma_phieu'] = f"PGN-{uuid.uuid4().hex}"

        form = PhieuGiaoNhanForm(data, files)
        if form.is_valid():
            routes = {
                'TKT_TO_TKCT': ('tkt', 'tkct', 'lich_thi'),
                'TKCT_TO_TKT': ('tkct', 'tkt', 'tui_phach'),
                'TKT_TO_DVCM': ('tkt', 'dvcm', 'tui_phach'),
                'TKT_TO_DVCM_PHUC_KHAO': ('tkt', 'dvcm', 'don_phuc_khao'),
                'DVCM_TO_GV': ('dvcm', 'gv', 'tui_phach'),
                'GV_TO_DVCM': ('gv', 'dvcm', 'tui_phach'),
                'DVCM_TO_TKT_PHUC_KHAO': ('dvcm', 'tkt', 'don_phuc_khao'),
                'DVCM_TO_TKT': ('dvcm', 'tkt', 'tui_phach'),
            }
            route = routes.get(form.cleaned_data['loai_phieu'])
            if not route or nguoi_giao.role != route[0] or form.cleaned_data['nguoi_nhan'].role != route[1] or not form.cleaned_data['nguoi_nhan'].is_active:
                raise ValueError('Loại phiếu hoặc vai trò bên giao, bên nhận không hợp lệ.')
            phieu = form.save(commit=False)
            validated_details = []
            details = data.get('chi_tiet', [])
            if isinstance(details, str):
                import json
                details = json.loads(details)
            if not isinstance(details, list) or not details:
                raise ValueError('Phiếu giao nhận phải có ít nhất một đối tượng bàn giao.')
            seen = set()
            for item in details:
                if not isinstance(item, dict):
                    raise ValueError('Chi tiết giao nhận không hợp lệ.')
                reference_keys = ('lich_thi', 'tui_phach', 'don_phuc_khao')
                if not item.get(route[2]) or any(item.get(key) for key in reference_keys if key != route[2]):
                    raise ValueError('Chi tiết không phù hợp với loại phiếu.')
                if item[route[2]] in seen:
                    raise ValueError('Đối tượng bàn giao bị trùng trong phiếu.')
                seen.add(item[route[2]])
                ct = ChiTietGiaoNhan(phieu=phieu, tinh_trang=item.get('tinh_trang'))
                if item.get('lich_thi'):
                    ct.lich_thi = LichThi.objects.select_for_update().filter(ma_lich_thi=item['lich_thi']).first()
                if item.get('tui_phach'):
                    ct.tui_phach = TuiPhach.objects.select_for_update().filter(ma_tui=item['tui_phach']).first()
                if item.get('don_phuc_khao'):
                    ct.don_phuc_khao = DonPhucKhao.objects.select_for_update().filter(ma_don=item['don_phuc_khao']).first()
                if not getattr(ct, route[2]):
                    raise ValueError('Không tìm thấy đối tượng được tham chiếu trong chi tiết giao nhận.')
                if phieu.loai_phieu == 'DVCM_TO_TKT_PHUC_KHAO' and not returnable_appeals(nguoi_giao).filter(pk=ct.don_phuc_khao_id).exists():
                    raise ValueError('Hồ sơ phải thuộc khoa, đã nhận và chấm xong, chưa có phiếu trả còn hiệu lực.')
                if phieu.loai_phieu == 'TKT_TO_DVCM_PHUC_KHAO' and ChiTietGiaoNhan.objects.filter(
                    don_phuc_khao=ct.don_phuc_khao, phieu__loai_phieu=phieu.loai_phieu,
                ).exclude(phieu__trang_thai='DaHuy').exists():
                    raise ValueError('Đơn đã có phiếu giao nhận còn hiệu lực.')
                if phieu.loai_phieu == 'TKT_TO_DVCM_PHUC_KHAO' and not ct.don_phuc_khao.effective_hoc_phan_id:
                    raise ValueError('Đơn chưa có học phần.')
                if phieu.loai_phieu == 'TKT_TO_DVCM_PHUC_KHAO' and not HocPhan.objects.filter(
                    faculty_scope(lookup='nhan_vien__user', value=phieu.nguoi_nhan), pk=ct.don_phuc_khao.effective_hoc_phan_id
                ).exists():
                    raise ValueError('Người nhận phải thuộc khoa quản lý học phần.')
                if phieu.loai_phieu == 'TKT_TO_DVCM_PHUC_KHAO' and (
                    ct.don_phuc_khao.trang_thai != 'DangXuLy' or not ct.don_phuc_khao.nguoi_cham_phuc_khao_id
                ):
                    raise ValueError('Đơn phúc khảo phải đã được phân công người chấm và ở trạng thái đang xử lý.')
                if sum(bool(getattr(ct, key)) for key in reference_keys) != 1:
                    raise ValueError('Mỗi chi tiết phải tham chiếu đúng một đối tượng bàn giao.')
                if phieu.loai_phieu == 'TKT_TO_TKCT' and ct.lich_thi.trang_thai_bai_thi != 'DaNhanBai':
                    raise ValueError('Chỉ bàn giao lịch đã nhận bài thi.')
                if ct.lich_thi_id or ct.tui_phach_id:
                    validate_transfer(phieu, ct)
                validated_details.append(ct)
            if settings.FIREBASE_NATIVE_HANDOVER:
                from .firestore_handover import create_receipt
                from .firestore_attendance import project
                project(create_receipt(phieu, validated_details, nguoi_giao))
                return PhieuGiaoNhan.objects.get(pk=phieu.pk)
            phieu.save(force_insert=True)
            for ct in validated_details:
                ct.save()
            return phieu
        else:
            raise ValueError(form.errors.as_json())


    @staticmethod
    @transaction.atomic
    def xac_nhan_nhan_phieu(ma_phieu: str, nguoi_xac_nhan: User) -> PhieuGiaoNhan:
        """
        Xác nhận đã nhận một phiếu giao nhận.
        """
        from django.conf import settings
        from django.db import connection
        if settings.FIREBASE_NATIVE_HANDOVER and connection.vendor == 'sqlite':
            with connection.cursor() as cursor:
                cursor.execute('UPDATE khaothi_app_phieugiaonhan SET ma_phieu=ma_phieu WHERE 0')
        phieu = PhieuGiaoNhan.objects.select_for_update().get(ma_phieu=ma_phieu)
        
        if phieu.nguoi_nhan != nguoi_xac_nhan:
            raise PermissionError("Bạn không phải là người nhận được chỉ định của phiếu này.")
            
        if phieu.trang_thai != 'ChoXacNhan':
            raise ValueError(f"Phiếu đang ở trạng thái '{phieu.get_trang_thai_display()}', không thể xác nhận.")

        details = list(phieu.chi_tiet.select_related('lich_thi', 'tui_phach', 'don_phuc_khao'))
        if not details:
            raise ValueError('Phiếu không có chi tiết bàn giao.')
        if phieu.loai_phieu == 'TKT_TO_TKCT':
            ids = [x.lich_thi_id for x in details]
            if None in ids or len(ids) != len(set(ids)):
                raise ValueError('Chi tiết lịch thi không hợp lệ.')
            lichs = list(LichThi.objects.select_for_update().filter(pk__in=ids))
            if len(lichs) != len(ids) or any(x.trang_thai_bai_thi != 'DaNhanBai' for x in lichs):
                raise ValueError('Lịch thi không còn ở trạng thái đã nhận bài.')
            if settings.FIREBASE_NATIVE_HANDOVER:
                from .firestore_handover import confirm_original
                from .firestore_attendance import project
                project(confirm_original(phieu, lichs, details, nguoi_xac_nhan))
                phieu.refresh_from_db()
                return phieu

        for ct in details:
            if ct.tui_phach_id:
                ct.tui_phach = TuiPhach.objects.select_for_update().get(pk=ct.tui_phach_id)
                validate_transfer(phieu, ct)
        if settings.FIREBASE_NATIVE_HANDOVER:
            from .firestore_handover import confirm_other
            from .firestore_attendance import project
            project(confirm_other(phieu, details, nguoi_xac_nhan))
            phieu.refresh_from_db()
            return phieu
        phieu.trang_thai = 'DaHoanTat'
        phieu.nguoi_xac_nhan = nguoi_xac_nhan
        phieu.ngay_xac_nhan = timezone.now()
        log_entry = f"Đã xác nhận bởi {nguoi_xac_nhan.full_name or nguoi_xac_nhan.username} vào lúc {timezone.now().strftime('%Y-%m-%d %H:%M:%S')}.\n"
        phieu.log_xac_nhan = (phieu.log_xac_nhan or "") + log_entry
        phieu.save()
        
        if phieu.loai_phieu == 'TKT_TO_TKCT':
            # DaChotCa is the existing entry state for anonymisation. Old pending
            # receipts without collected papers still have to close attendance.
            collected = set(TuiBaiThi.objects.filter(
                lich_thi_id__in=ids, trang_thai='DaThuHoi'
            ).values_list('lich_thi_id', flat=True))
            LichThi.objects.filter(pk__in=collected).update(trang_thai_bai_thi='DaChotCa')
            LichThi.objects.filter(pk__in=set(ids) - collected).update(trang_thai_bai_thi='DaBanGiao')
        elif phieu.loai_phieu == 'TKCT_TO_TKT':
            TuiPhach.objects.filter(pk__in=[x.tui_phach_id for x in details if x.tui_phach_id]).update(trang_thai='DaTraVeTKT')
        elif phieu.loai_phieu == 'TKT_TO_DVCM':
            TuiPhach.objects.filter(pk__in=[x.tui_phach_id for x in details if x.tui_phach_id]).update(trang_thai='DaGiaoDVCM')
        # DVCM_TO_TKT records custody on the receipt only. Keep the score workflow intact.
        return phieu


def reconciliation_problem(bag, codes):
    if not codes or (bag.so_luong_bai and len(codes) != bag.so_luong_bai):
        return 'Thiếu mã phách hoặc số mã không khớp số bài.'
    if any(getattr(getattr(m, 'doi_soat', None), 'trang_thai', '') == 'Lech' for m in codes):
        return 'Còn mã phách lệch điểm. Cần kiểm tra hồ sơ đối soát.'
    if any(getattr(m, 'doi_soat', None) is None or m.doi_soat.trang_thai not in ('DaDoiSoat', 'DaPhucKhao')
           or m.doi_soat.diem_cuoi_cung is None for m in codes):
        return 'Thiếu kết quả đối soát cuối cùng. Cần kiểm tra hồ sơ gốc.'
    return ''


def score_stage(bag, restored, *, codes=None, all_final=None):
    # DaKhoa is also used before grading. Identity restoration disambiguates it.
    if bag.trang_thai == 'DaTraVeTKT':
        # Older DVCM receipts overwrote the score stage. Require actual final results.
        if all_final is None:
            if codes is None:
                codes = list(bag.danh_sach_phach.all())
            all_final = bool(codes) and all(getattr(m, 'doi_soat', None) is not None
                                          and m.doi_soat.trang_thai in ('DaDoiSoat', 'DaPhucKhao')
                                          and m.doi_soat.diem_cuoi_cung is not None for m in codes)
        if all_final:
            if bag.ngay_duyet_diem:
                return 'DaDuyetBangDiem'
            return 'KhoaDaPheDuyet' if bag.ngay_duyet_khoa else 'DaDoiChieu'
    if bag.trang_thai == 'DaKhoa':
        if bag.ngay_duyet_diem:
            return 'DaDuyetBangDiem'
        if restored:
            return 'KhoaDaPheDuyet' if bag.ngay_duyet_khoa else 'DaDoiChieu'
    return bag.trang_thai


def restored_bag(bag):
    codes = bag.danh_sach_phach.all()
    return codes.exists() and not codes.filter(thi_sinh__ngay_hoi_phach__isnull=True).exists()


def grader_handover_options(bag, actor, *, exclude_id=None, scores=None):
    """Determine custody from receipts without changing the score workflow."""
    receipts = [row.phieu for row in bag.giao_nhan_chi_tiet.all()
                if row.phieu_id != exclude_id and row.phieu.trang_thai != 'DaHuy']
    sent = [p for p in receipts if p.loai_phieu == 'DVCM_TO_GV']
    returned = [p for p in receipts if p.loai_phieu == 'GV_TO_DVCM']
    outstanding = bool(sent) and not any(p.trang_thai == 'DaHoanTat' for p in returned)
    options = {'graderIds': [], 'canReturnToFaculty': False, 'awaitingGraderReturn': outstanding}
    if returned or any(p.loai_phieu == 'DVCM_TO_TKT' for p in receipts):
        return options
    assignments = [a for a in bag.phan_cong_cham.all()
                   if a.loai_phan_cong == 'ChamChinh' and a.giang_vien.user_id]
    if actor.role == 'dvcm' and not sent and bag.trang_thai == 'DangCham':
        options['graderIds'] = [a.giang_vien.user_id for a in assignments]
    if actor.role != 'gv' or not any(a.giang_vien.user_id == actor.pk for a in assignments):
        return options
    if not any(p.nguoi_nhan_id == actor.pk and p.trang_thai == 'DaHoanTat' for p in sent):
        return options
    codes = [m.pk for m in bag.danh_sach_phach.all()]
    if scores is None:
        scores = dict(DiemThi.objects.filter(can_bo__user=actor, ma_phach__tui_phach=bag)
                      .values_list('ma_phach_id', 'diem'))
    options['canReturnToFaculty'] = bool(codes) and all(scores.get(code) is not None for code in codes)
    return options


def validate_transfer(receipt, detail):
    route = receipt.loai_phieu
    if route not in ('TKT_TO_TKCT', 'TKCT_TO_TKT', 'TKT_TO_DVCM', 'DVCM_TO_TKT', 'DVCM_TO_GV', 'GV_TO_DVCM'):
        return
    previous = ChiTietGiaoNhan.objects.filter(phieu__loai_phieu=route).exclude(
        phieu=receipt).exclude(phieu__trang_thai='DaHuy')
    bag = detail.tui_phach
    if not bag:
        if previous.filter(lich_thi_id=detail.lich_thi_id).exists():
            raise ValueError('Lịch thi đã có phiếu bàn giao còn hiệu lực.')
        return
    if previous.filter(tui_phach=bag).exists():
        raise ValueError('Túi đã có phiếu bàn giao còn hiệu lực.')
    if route == 'TKCT_TO_TKT':
        if bag.trang_thai != 'DaKhoa' or bag.ngay_duyet_diem or bag.phan_cong_cham.exists() or restored_bag(bag):
            raise ValueError('Chỉ trả túi đã khóa phách và chưa chuyển sang chấm.')
    if route == 'TKT_TO_DVCM':
        if not available_teaching_bags().filter(pk=bag.pk).exists():
            raise ValueError('Túi chưa sẵn sàng để giao cho ĐVCM.')
    if route in ('TKT_TO_DVCM', 'DVCM_TO_TKT', 'DVCM_TO_GV', 'GV_TO_DVCM'):
        faculty_user = receipt.nguoi_nhan if route in ('TKT_TO_DVCM', 'GV_TO_DVCM') else receipt.nguoi_giao
        if not HocPhan.objects.filter(faculty_scope(lookup='nhan_vien__user', value=faculty_user), pk=bag.hoc_phan_id).exists():
            raise ValueError('ĐVCM phải thuộc khoa quản lý học phần.')
    if route in ('DVCM_TO_GV', 'GV_TO_DVCM', 'DVCM_TO_TKT'):
        options = grader_handover_options(bag, receipt.nguoi_giao, exclude_id=receipt.pk)
        if route == 'DVCM_TO_GV' and receipt.nguoi_nhan_id not in options['graderIds']:
            raise ValueError('Túi phải đang chấm và người nhận phải được phân công chấm chính.')
        if route == 'GV_TO_DVCM' and not options['canReturnToFaculty']:
            raise ValueError('Chỉ giảng viên đã nhận túi và nhập đủ điểm của mình mới được trả túi.')
        if route == 'DVCM_TO_TKT' and options['awaitingGraderReturn']:
            raise ValueError('ĐVCM chưa nhận lại túi từ giảng viên.')
    if route == 'DVCM_TO_TKT' and score_stage(bag, restored_bag(bag)) not in (
            'DaDoiChieu', 'KhoaDaPheDuyet', 'DaDuyetBangDiem'):
        raise ValueError('Chỉ trả bài sau khi đã đối chiếu điểm.')


def available_teaching_bags():
    from django.db.models import Q
    from ..models import TuiPhach
    returned = Q(trang_thai='DaTraVeTKT', giao_nhan_chi_tiet__phieu__loai_phieu='TKCT_TO_TKT',
                 giao_nhan_chi_tiet__phieu__trang_thai='DaHoanTat')
    return TuiPhach.objects.filter(Q(trang_thai='MoiTao', danh_sach_phach__isnull=True) | returned).exclude(
        phan_cong_cham__isnull=False
    ).exclude(
        pk__in=TuiPhach.objects.filter(giao_nhan_chi_tiet__phieu__loai_phieu='TKT_TO_DVCM',
                                       giao_nhan_chi_tiet__phieu__trang_thai__in=['DaXacNhan','DaHoanTat'])
    ).distinct()


def returnable_appeals(user):
    received = ChiTietGiaoNhan.objects.filter(
        phieu__loai_phieu='TKT_TO_DVCM_PHUC_KHAO', phieu__trang_thai='DaHoanTat',
        don_phuc_khao_id=models.OuterRef('pk'),
    )
    returned = ChiTietGiaoNhan.objects.filter(
        phieu__loai_phieu='DVCM_TO_TKT_PHUC_KHAO', don_phuc_khao_id=models.OuterRef('pk'),
    ).exclude(phieu__trang_thai='DaHuy')
    return DonPhucKhao.objects.filter(
        models.Exists(received), ~models.Exists(returned),
        appeal_faculty_scope(user), diem_phuc_khao_cuoi__isnull=False,
        trang_thai__in=['DaXuLy', 'DaPheDuyet', 'DaHoanThanh', 'DaCongBo'],
    )
