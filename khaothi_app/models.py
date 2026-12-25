from django.db import models
from django.contrib.auth.models import AbstractUser
from django.conf import settings
from django.core.files.storage import FileSystemStorage
from django.utils.deconstruct import deconstructible
from django.utils import timezone


@deconstructible
class PrivateUploadStorage(FileSystemStorage):
    def __init__(self):
        super().__init__(location=settings.PRIVATE_UPLOAD_ROOT, base_url='/private-files/')


private_upload_storage = PrivateUploadStorage()


# ===================================================================
# 0. ABSTRACT MIXINS: Tái sử dụng cho Audit Timestamps
# ===================================================================

class TimestampMixin(models.Model):
    """Abstract mixin tự động thêm created_at và updated_at cho mọi model kế thừa."""
    created_at = models.DateTimeField(auto_now_add=True, verbose_name="Ngày tạo")
    updated_at = models.DateTimeField(auto_now=True, verbose_name="Cập nhật lần cuối")

    class Meta:
        abstract = True

# ===================================================================
# 1. CORE MODELS: Người dùng và Phân quyền
# ===================================================================

class User(AbstractUser):
    ROLE_CHOICES = (
        ('tkt', 'Tổ Khảo thí'),
        ('tkct', 'Thư ký Chấm thi'),
        ('dvcm', 'Đơn vị Chuyên môn'),
        ('gv', 'Giảng viên'),
        ('ldp', 'Lãnh đạo phòng'),
        ('cvht', 'Cố vấn học tập / Admin'),
    )
    role = models.CharField(max_length=10, choices=ROLE_CHOICES, blank=True, null=True)
    full_name = models.CharField(max_length=255, blank=True, null=True, verbose_name="Họ và Tên")

    def __str__(self):
        return self.username


class CatalogSource(models.Model):
    class Mode(models.TextChoices):
        LOCAL = 'LOCAL', 'Nội bộ'
        HYBRID = 'HYBRID', 'Kết hợp'
        MIS = 'MIS', 'Chỉ MIS'

    catalog = models.CharField(max_length=40, primary_key=True)
    mode = models.CharField(max_length=10, choices=Mode, default=Mode.LOCAL)
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(User, null=True, on_delete=models.SET_NULL)


class CatalogRecord(models.Model):
    class Source(models.TextChoices):
        UNKNOWN = 'UNKNOWN', 'Chưa xác định'
        LOCAL = 'LOCAL', 'Nội bộ'
        EXCEL = 'EXCEL', 'Excel'
        MIS = 'MIS', 'MIS'

    data_source = models.CharField(max_length=10, choices=Source, default=Source.UNKNOWN, editable=False)
    external_id = models.CharField(max_length=128, null=True, unique=True, editable=False)
    last_synced_at = models.DateTimeField(null=True, editable=False)
    mis_revision = models.PositiveBigIntegerField(null=True, editable=False)

    class Meta:
        abstract = True


class CatalogChange(models.Model):
    catalog = models.CharField(max_length=40, db_index=True)
    record_key = models.CharField(max_length=150)
    source = models.CharField(max_length=10)
    operation = models.CharField(max_length=24)
    detail = models.TextField(blank=True)
    actor = models.ForeignKey(User, null=True, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ('-created_at', '-pk')


class CatalogConflict(models.Model):
    class Status(models.TextChoices):
        OPEN = 'OPEN', 'Chờ đối chiếu'
        RESOLVED = 'RESOLVED', 'Đã đồng bộ'
        DISMISSED = 'DISMISSED', 'Giữ dữ liệu hiện tại'

    catalog = models.CharField(max_length=40)
    external_id = models.CharField(max_length=128)
    revision = models.PositiveBigIntegerField()
    proposed = models.JSONField()
    fingerprint = models.CharField(max_length=64)
    issue = models.TextField()
    status = models.CharField(max_length=12, choices=Status, default=Status.OPEN)
    created_at = models.DateTimeField(auto_now_add=True)
    handled_at = models.DateTimeField(null=True)
    handled_by = models.ForeignKey(User, null=True, on_delete=models.PROTECT)
    reason = models.TextField(blank=True)

    class Meta:
        ordering = ('-pk',)
        indexes = [models.Index(fields=['catalog', 'status'])]
        constraints = [models.UniqueConstraint(
            fields=['catalog', 'fingerprint'], condition=models.Q(status='OPEN'),
            name='unique_open_catalog_conflict',
        )]


class Khoa(CatalogRecord):
    ma_khoa = models.CharField(max_length=50, primary_key=True)
    ten_khoa = models.CharField(max_length=255)

    def __str__(self):
        return self.ten_khoa


class BoMon(CatalogRecord):
    """Bộ môn trực thuộc Khoa (VD: Bộ môn CNTT, Bộ môn Khoa học Máy tính)"""
    ma_bo_mon = models.CharField(max_length=50, primary_key=True)
    ten_bo_mon = models.CharField(max_length=255)
    khoa = models.ForeignKey(Khoa, on_delete=models.CASCADE, related_name='bo_mon')

    class Meta:
        verbose_name = "Bộ môn"
        verbose_name_plural = "Bộ môn"

    def __str__(self):
        return f"{self.ten_bo_mon} ({self.khoa.ten_khoa})"


class FacultyAssignmentMixin(models.Model):
    """Store a direct faculty OR a department, never a duplicate faculty."""
    class Meta:
        abstract = True

    @property
    def effective_khoa(self):
        return self.bo_mon.khoa if self.bo_mon_id else self.khoa

    @property
    def effective_khoa_id(self):
        return self.bo_mon.khoa_id if self.bo_mon_id else self.khoa_id

    def save(self, *args, **kwargs):
        fields = kwargs.get('update_fields')
        if fields is not None:
            fields = set(fields)
            if not fields & {'khoa', 'khoa_id', 'bo_mon', 'bo_mon_id'}:
                return super().save(*args, **kwargs)
            if self.pk and not fields & {'bo_mon', 'bo_mon_id'}:
                previous = type(self).objects.using(kwargs.get('using') or self._state.db or 'default').filter(
                    pk=self.pk).values_list('bo_mon_id', flat=True).first()
                if previous != self.bo_mon_id:
                    from django.core.exceptions import ValidationError
                    raise ValidationError({'bo_mon': 'Cần lưu đồng thời bộ môn khi thay đổi đơn vị quản lý.'})
        if self.bo_mon_id:
            from django.core.exceptions import ValidationError
            if self.khoa_id and self.khoa_id != self.bo_mon.khoa_id:
                raise ValidationError({'khoa': 'Bộ môn không thuộc khoa đã chọn.'})
            self.khoa_id = None
            if kwargs.get('update_fields') is not None:
                kwargs['update_fields'] = set(kwargs['update_fields']) | {'khoa'}
        return super().save(*args, **kwargs)


class GiangVien(FacultyAssignmentMixin, CatalogRecord):
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='giang_vien_profile', null=True, blank=True)
    ma_giang_vien = models.CharField(max_length=50, primary_key=True)
    ho_ten = models.CharField(max_length=255)
    khoa = models.ForeignKey(Khoa, on_delete=models.PROTECT, related_name='giang_vien', null=True, blank=True)
    bo_mon = models.ForeignKey(BoMon, on_delete=models.PROTECT, related_name='giang_vien', null=True, blank=True)
    sdt = models.CharField(max_length=20, null=True, blank=True)

    class Meta:
        constraints = [models.CheckConstraint(condition=models.Q(bo_mon__isnull=True) | models.Q(khoa__isnull=True),
                                              name='gv_single_faculty_source')]

    def __str__(self):
        return self.ho_ten


class NhanVien(CatalogRecord):
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='nhan_vien_profile', null=True, blank=True)
    ma_nhan_vien = models.CharField(max_length=50, primary_key=True)
    ho_ten = models.CharField(max_length=255)
    don_vi = models.CharField(max_length=255, null=True, blank=True)
    khoa = models.ForeignKey(Khoa, on_delete=models.PROTECT, related_name='nhan_vien', null=True, blank=True)
    sdt = models.CharField(max_length=20, null=True, blank=True)

    def __str__(self):
        return f"{self.ho_ten} ({self.ma_nhan_vien})"


# ===================================================================
# 2. STUDENT & CLASS MODELS: Sinh viên và Lớp
# ===================================================================

class LopHanhChinh(CatalogRecord):
    ma_lop = models.CharField(max_length=50, primary_key=True)
    ten_lop = models.CharField(max_length=255)
    nganh = models.CharField(max_length=255, null=True, blank=True)

    def __str__(self):
        return self.ten_lop


class SinhVien(CatalogRecord):
    ma_sinh_vien = models.CharField(max_length=50, primary_key=True)
    user = models.OneToOneField(User, on_delete=models.SET_NULL, related_name='sinh_vien_profile', null=True, blank=True, editable=False)
    ho_ten = models.CharField(max_length=255)
    lop_hanh_chinh = models.ForeignKey(LopHanhChinh, on_delete=models.PROTECT, related_name='sinh_vien', null=True, blank=True)
    debt = models.DecimalField(max_digits=15, decimal_places=2, default=0.0)
    is_eligible = models.BooleanField(default=True)
    khoa_tuyen_sinh = models.PositiveSmallIntegerField(null=True, blank=True, db_index=True, verbose_name="Khóa tuyển sinh")
    ma_quy_che_dao_tao = models.CharField(max_length=100, null=True, blank=True, verbose_name="Mã quy chế đào tạo áp dụng")

    def __str__(self):
        return f"{self.ho_ten} ({self.ma_sinh_vien})"


# ===================================================================
# 3. EXAMINATION STRUCTURE MODELS: Cấu trúc kỳ thi, học phần, lịch thi
# ===================================================================

class KyThi(TimestampMixin):
    STATUS_CHOICES = (
        ('MoiTao', 'Mới tạo'),
        ('DangDienRa', 'Đang diễn ra'),
        ('DaPheDuyet', 'Đã phê duyệt'),
        ('DaKetThuc', 'Đã kết thúc'),
    )
    ma_ky_thi = models.CharField(max_length=50, primary_key=True)
    ten_ky_thi = models.CharField(max_length=255, verbose_name="Tên Kỳ thi")
    nam_hoc = models.CharField(max_length=20, verbose_name="Năm học")
    hoc_ky = models.CharField(max_length=20, verbose_name="Học kỳ")
    trang_thai = models.CharField(max_length=50, choices=STATUS_CHOICES, default='MoiTao')
    dot_thi = models.CharField(max_length=50, blank=True, null=True)
    mo_ta = models.TextField(blank=True, null=True)
    ngay_bat_dau = models.DateField(verbose_name="Ngày bắt đầu", null=True, blank=True)
    ngay_ket_thuc = models.DateField(verbose_name="Ngày kết thúc", null=True, blank=True)
    
    nguoi_tao = models.ForeignKey(User, on_delete=models.SET_NULL, related_name='ky_thi_da_tao', null=True, blank=True, verbose_name="Người tạo")
    nguoi_phe_duyet = models.ForeignKey(User, on_delete=models.SET_NULL, related_name='ky_thi_da_phe_duyet', null=True, blank=True)
    ngay_phe_duyet = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return self.ten_ky_thi


class HocPhan(FacultyAssignmentMixin, CatalogRecord):
    ma_hoc_phan = models.CharField(max_length=50, primary_key=True)
    ma_hp = models.CharField(max_length=50, null=True, blank=True)
    ten_hoc_phan = models.CharField(max_length=255, verbose_name="Tên Học phần")
    so_tin_chi = models.PositiveIntegerField(default=3)
    khoa = models.ForeignKey(Khoa, on_delete=models.PROTECT, related_name='hoc_phan', null=True, blank=True)
    bo_mon = models.ForeignKey(BoMon, on_delete=models.PROTECT, related_name='hoc_phan', null=True, blank=True)

    class Meta:
        constraints = [models.CheckConstraint(condition=models.Q(bo_mon__isnull=True) | models.Q(khoa__isnull=True),
                                              name='hp_single_faculty_source')]

    def __str__(self):
        return f"{self.ten_hoc_phan} ({self.ma_hoc_phan})"


class LopHocPhan(CatalogRecord):
    ma_lop_hp = models.CharField(max_length=50, primary_key=True)
    hoc_phan = models.ForeignKey(HocPhan, on_delete=models.CASCADE, related_name='lop_hoc_phan')
    hoc_ky = models.CharField(max_length=20)
    nam_hoc = models.CharField(max_length=20)
    giang_vien = models.ForeignKey(GiangVien, on_delete=models.SET_NULL, null=True, blank=True, related_name='lop_hoc_phan')

    def __str__(self):
        if self.hoc_phan and self.hoc_phan.ten_hoc_phan:
            return f"{self.hoc_phan.ten_hoc_phan} ({self.ma_lop_hp})"
        return self.ma_lop_hp


class LopHocPhanSinhVien(CatalogRecord):
    lop_hp = models.ForeignKey(LopHocPhan, on_delete=models.CASCADE, related_name='sinh_vien_lien_ket')
    sinh_vien = models.ForeignKey(SinhVien, on_delete=models.CASCADE, related_name='lop_hp_lien_ket')
    is_eligible = models.BooleanField(default=True)

    class Meta:
        unique_together = ('lop_hp', 'sinh_vien')


class CaThi(TimestampMixin):
    ma_ca_thi = models.CharField(max_length=50, primary_key=True)
    ky_thi = models.ForeignKey(KyThi, on_delete=models.CASCADE, related_name='ca_thi', null=True, blank=True)
    ten_ca = models.CharField(max_length=100, verbose_name="Tên Ca thi")
    ngay_thi = models.DateField(verbose_name="Ngày thi", null=True, blank=True)
    gio_bat_dau = models.TimeField(verbose_name="Giờ bắt đầu")
    gio_ket_thuc = models.TimeField(verbose_name="Giờ kết thúc")
    note = models.TextField(blank=True, null=True)

    def __str__(self):
        return f"{self.ten_ca} - {self.ngay_thi}"


class PhongThi(CatalogRecord):
    ma_phong = models.CharField(max_length=50, primary_key=True)
    ten_phong = models.CharField(max_length=255)
    loai_phong = models.CharField(max_length=50, null=True, blank=True)
    suc_chua = models.PositiveIntegerField(default=0)
    vi_tri = models.CharField(max_length=255, null=True, blank=True)
    trang_thai = models.CharField(max_length=50, default='KhaDung')
    ghi_chu = models.TextField(null=True, blank=True)

    def __str__(self):
        return self.ten_phong


class EligibilityPolicy(models.Model):
    subject = models.ForeignKey(HocPhan, on_delete=models.PROTECT)
    year = models.CharField(max_length=30)
    semester = models.CharField(max_length=30)
    criteria = models.JSONField(default=list)
    basis = models.TextField()
    created_by = models.ForeignKey(User, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ('-pk',)
        indexes = [models.Index(fields=['subject', 'year', 'semester'])]


class EligibilityReview(models.Model):
    course = models.ForeignKey(LopHocPhan, on_delete=models.PROTECT)
    policy = models.ForeignKey(EligibilityPolicy, on_delete=models.PROTECT)
    fingerprint = models.CharField(max_length=64)
    roster = models.JSONField(default=list)
    submitted_by = models.ForeignKey(User, on_delete=models.PROTECT, related_name='+')
    submitted_at = models.DateTimeField(auto_now_add=True)
    status = models.CharField(max_length=12, choices=[
        ('PENDING', 'Chờ duyệt'), ('APPROVED', 'Đã chốt'), ('REJECTED', 'Trả lại'),
        ('SUPERSEDED', 'Đã thay thế')], default='PENDING')
    reviewed_by = models.ForeignKey(User, null=True, on_delete=models.PROTECT, related_name='+')
    reviewed_at = models.DateTimeField(null=True)
    note = models.TextField(blank=True)

    class Meta:
        ordering = ('-pk',)
        constraints = [models.UniqueConstraint(fields=['course'], condition=models.Q(status='PENDING'),
                                                name='one_pending_eligibility_review')]


class LichThi(TimestampMixin):
    eligibility_review = models.ForeignKey(EligibilityReview, null=True, blank=True, on_delete=models.PROTECT)
    ma_lich_thi = models.CharField(max_length=50, primary_key=True)
    lop_hp = models.ForeignKey(LopHocPhan, on_delete=models.CASCADE, related_name='lich_thi', null=True, blank=True)
    ca_thi = models.ForeignKey(CaThi, on_delete=models.CASCADE, related_name='lich_thi')
    phong_thi = models.ForeignKey(PhongThi, on_delete=models.CASCADE, related_name='lich_thi')
    so_luong_sv = models.PositiveIntegerField(default=0)
    
    STATUS_CHOICES = (
        ('ChuaNhanBai', 'Chưa nhận bài'),
        ('ChoNhanTKT', 'Đã chốt ca, chờ Tổ Khảo thí nhận bài'),
        ('DaNhanBai', 'Đã nhận bài'),
        ('DaBanGiao', 'Đã bàn giao cho Thư ký'),
        ('DaChotCa', 'Đã chốt ca coi thi'),
        ('DaLamPhach', 'Đã làm phách'),
        ('DaTraVe', 'Đã trả về từ Thư ký'),
    )
    trang_thai_bai_thi = models.CharField(max_length=50, choices=STATUS_CHOICES, default='ChuaNhanBai')

    def __init__(self, *args, **kwargs):
        # Backward compatibility for old fixtures/importers.  CaThi is the
        # single source of truth; legacy duplicate values are intentionally ignored.
        kwargs.pop('ky_thi', None)
        kwargs.pop('ky_thi_id', None)
        kwargs.pop('ngay_thi', None)
        super().__init__(*args, **kwargs)

    @property
    def ky_thi(self):
        return self.ca_thi.ky_thi

    @property
    def ky_thi_id(self):
        return self.ca_thi.ky_thi_id

    @property
    def ngay_thi(self):
        return self.ca_thi.ngay_thi

    def __str__(self):
        return self.ma_lich_thi


class DanhSachThiSinh(models.Model):
    lich_thi = models.ForeignKey(LichThi, on_delete=models.CASCADE, related_name='danh_sach_thi_sinh')
    sinh_vien = models.ForeignKey(SinhVien, on_delete=models.CASCADE, related_name='lich_thi_tham_gia')
    sbd = models.CharField(max_length=50)
    trang_thai_diem_danh = models.CharField(max_length=50, default='ChuaDiemDanh')
    lan_danh_gia = models.PositiveSmallIntegerField(default=1, verbose_name="Lần đánh giá")
    diem_cuoi_cung = models.DecimalField(max_digits=4, decimal_places=2, null=True, blank=True)
    ngay_hoi_phach = models.DateTimeField(null=True, blank=True)
    nguoi_hoi_phach = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='danh_sach_da_hoi_phach')

    class Meta:
        unique_together = ('lich_thi', 'sinh_vien')


# ===================================================================
# 4. COI THI MODELS: Công tác coi thi & vi phạm
# ===================================================================

class PhanCongCoiThi(TimestampMixin):
    STATUS_CHOICES = (
        ('HieuLuc', 'Có hiệu lực'),
        ('DaThayThe', 'Đã được thay thế'),
    )
    lich_thi = models.ForeignKey(LichThi, on_delete=models.CASCADE, related_name='phan_cong_coi_thi')
    can_bo = models.ForeignKey(GiangVien, on_delete=models.CASCADE, related_name='phan_cong_coi_thi')
    vai_tro = models.CharField(max_length=100)
    actual_hours = models.DecimalField(max_digits=4, decimal_places=2, default=2.0)
    price_per_hour = models.DecimalField(max_digits=10, decimal_places=2, default=100000.0)
    is_confirmed = models.BooleanField(default=False)
    ngay_xac_nhan = models.DateTimeField(null=True, blank=True, verbose_name="Ngày xác nhận")
    trang_thai = models.CharField(max_length=30, choices=STATUS_CHOICES, default='HieuLuc')

    class Meta:
        unique_together = ('lich_thi', 'can_bo')


class BienBanViPham(TimestampMixin):
    lich_thi = models.ForeignKey(LichThi, on_delete=models.CASCADE, related_name='bien_ban_vi_pham')
    sinh_vien = models.ForeignKey(SinhVien, on_delete=models.CASCADE, related_name='bien_ban_vi_pham')
    noi_dung = models.TextField()
    hinh_thuc_xu_ly = models.CharField(max_length=100)
    nguoi_lap = models.ForeignKey(User, on_delete=models.PROTECT, related_name='bien_ban_da_lap')

    class Meta:
        unique_together = ('lich_thi', 'sinh_vien')


class SuCoCoiThi(TimestampMixin):
    LOAI_CHOICES = (
        ('vi_pham', 'Vi phạm quy chế'),
        ('mat_dien', 'Mất điện/kết nối'),
        ('de_thieu', 'Đề thiếu/mờ'),
        ('khac', 'Khác'),
    )
    lich_thi = models.ForeignKey(LichThi, on_delete=models.CASCADE, related_name='su_co_coi_thi')
    sinh_vien = models.ForeignKey(SinhVien, on_delete=models.SET_NULL, null=True, blank=True, related_name='su_co_coi_thi')
    loai = models.CharField(max_length=30, choices=LOAI_CHOICES)
    noi_dung = models.TextField()
    phuong_an_xu_ly = models.TextField(blank=True, default='')
    nguoi_lap = models.ForeignKey(User, on_delete=models.PROTECT, related_name='su_co_coi_thi_da_lap')
    trang_thai = models.CharField(max_length=30, default='ChoDuyet')


class YeuCauThayTheCoiThi(TimestampMixin):
    STATUS_CHOICES = (
        ('ChoXuLy', 'Chờ xử lý'),
        ('DaXuLy', 'Đã xử lý'),
        ('TuChoi', 'Từ chối'),
    )
    phan_cong = models.ForeignKey(PhanCongCoiThi, on_delete=models.PROTECT, related_name='yeu_cau_thay_the')
    phan_cong_moi = models.OneToOneField(PhanCongCoiThi, on_delete=models.PROTECT, related_name='yeu_cau_thay_the_nguon', null=True, blank=True)
    can_bo_thay_the = models.ForeignKey('GiangVien', on_delete=models.PROTECT, related_name='yeu_cau_thay_the_duoc_chon', null=True, blank=True)
    ly_do = models.TextField()
    nguoi_lap = models.ForeignKey(User, on_delete=models.PROTECT, related_name='yeu_cau_thay_the_da_lap')
    trang_thai = models.CharField(max_length=30, choices=STATUS_CHOICES, default='ChoXuLy')
    nguoi_xu_ly = models.ForeignKey(User, on_delete=models.SET_NULL, related_name='yeu_cau_thay_the_da_xu_ly', null=True, blank=True)
    ngay_xu_ly = models.DateTimeField(null=True, blank=True)
    ghi_chu_xu_ly = models.TextField(blank=True, default='')


# ===================================================================
# 5. DE THI & IN SAO MODELS: Quản lý Đề thi và Đợt in sao
# ===================================================================

class DeThi(TimestampMixin):
    ky_thi = models.ForeignKey(KyThi, on_delete=models.PROTECT, related_name='de_thi', null=True, blank=True)
    nguoi_tao = models.ForeignKey(User, on_delete=models.PROTECT, related_name='de_thi_da_tao', null=True, blank=True)
    nguoi_duyet = models.ForeignKey(User, on_delete=models.PROTECT, related_name='de_thi_da_duyet', null=True, blank=True)
    ngay_duyet = models.DateTimeField(null=True, blank=True)
    ma_de_thi = models.CharField(max_length=50, primary_key=True)
    hoc_phan = models.ForeignKey(HocPhan, on_delete=models.CASCADE, related_name='de_thi')
    trang_thai = models.CharField(max_length=50, default='MoiTao')

    def __str__(self):
        return self.ma_de_thi


class NopDeThi(models.Model):
    de_thi = models.ForeignKey(DeThi, on_delete=models.CASCADE, related_name='nop_de_thi')
    nguoi_nop = models.ForeignKey(User, on_delete=models.PROTECT, related_name='de_thi_da_nop')
    thoi_gian_nop = models.DateTimeField(auto_now_add=True)
    tep_dinh_kem = models.CharField(max_length=255, null=True, blank=True)


class RaSoatDeThi(models.Model):
    de_thi = models.ForeignKey(DeThi, on_delete=models.CASCADE, related_name='ra_soat_de_thi')
    nguoi_rao_soat = models.ForeignKey(User, on_delete=models.PROTECT, related_name='de_thi_da_rao_soat')
    ket_qua = models.TextField()
    ghi_chu = models.TextField(null=True, blank=True)


class DotInSao(TimestampMixin):
    ma_dot_in_sao = models.CharField(max_length=50, primary_key=True)
    de_thi = models.ForeignKey(DeThi, on_delete=models.CASCADE, related_name='dot_in_sao')
    thoi_gian = models.DateTimeField()
    so_luong_ban_in = models.PositiveIntegerField(default=0)
    trang_thai = models.CharField(max_length=50, default='ChuaIn')


class NhatKyInSao(models.Model):
    request_id = models.UUIDField(null=True, blank=True, unique=True)
    dot_in_sao = models.ForeignKey(DotInSao, on_delete=models.CASCADE, related_name='nhat_ky')
    thoi_gian = models.DateTimeField(auto_now_add=True)
    nguoi_thuc_hien = models.ForeignKey(User, on_delete=models.PROTECT, related_name='nhat_ky_in_sao_thuc_hien')
    nguoi_giam_sat = models.ForeignKey(User, on_delete=models.PROTECT, related_name='nhat_ky_in_sao_giam_sat')
    so_ban_in = models.PositiveIntegerField(default=0)
    ghi_chu = models.TextField(null=True, blank=True)
    bien_ban_file = models.CharField(max_length=255, null=True, blank=True)


# ===================================================================
# 6. GRADING PROCESS MODELS: Quy trình làm phách & Chấm thi
# ===================================================================

class TuiBaiThi(TimestampMixin):
    STATUS_CHOICES = (
        ('ChoThuHoi', 'Chờ thu hồi sau ca thi'),
        ('DaThuHoi', 'Đã thu hồi, chờ làm phách'),
        ('DaLamPhach', 'Đã làm phách'),
    )
    ma_tui_bai = models.CharField(max_length=50, primary_key=True)
    lich_thi = models.OneToOneField(LichThi, on_delete=models.CASCADE, related_name='tui_bai_thi')
    so_luong_bai = models.PositiveIntegerField(default=0)
    trang_thai = models.CharField(max_length=50, choices=STATUS_CHOICES, default='ChoThuHoi')

    def __str__(self):
        return self.ma_tui_bai


class TuiPhach(TimestampMixin):
    ngay_cong_bo_diem = models.DateTimeField(null=True, blank=True)
    nguoi_cong_bo_diem = models.ForeignKey(User, on_delete=models.PROTECT, null=True, blank=True,
                                          related_name='tui_da_cong_bo_diem')
    STATUS_CHOICES = (
        ('MoiTao', 'Mới tạo'),
        ('DaGiaoDVCM', 'Đã giao cho ĐVCM'),
        ('DangCham', 'Đang chấm'),
        ('ChoKhopDiem', 'Chờ khớp điểm'),
        ('DaKhopDiem', 'Đã khớp điểm'),
        ('DaTraVeTKT', 'Đã trả về TKT'),
        ('DaDoiChieu', 'Đã đối chiếu hợp lệ'),
        ('KhoaDaPheDuyet', 'Khoa đã phê duyệt'),
        ('DaDuyetBangDiem', 'Đã duyệt bảng điểm (LĐP)'),
        ('DaKhoa', 'Đã khóa phách'),
    )
    ma_tui = models.CharField(max_length=50, primary_key=True)
    hoc_phan = models.ForeignKey(HocPhan, on_delete=models.CASCADE, related_name='tui_phach', null=True, blank=True)
    ky_thi = models.ForeignKey('KyThi', on_delete=models.SET_NULL, related_name='tui_phach', null=True, blank=True, verbose_name="Kỳ thi")
    so_luong_bai = models.PositiveIntegerField(default=0)
    mat_khau_khoa = models.CharField(max_length=128, null=True, blank=True)
    trang_thai = models.CharField(max_length=50, choices=STATUS_CHOICES, default='MoiTao')

    # Phê duyệt cấp Khoa (ĐVCM)
    nguoi_duyet_khoa = models.ForeignKey(User, on_delete=models.SET_NULL, related_name='tui_phach_khoa_duyet', null=True, blank=True, verbose_name="Người duyệt cấp Khoa")
    ngay_duyet_khoa = models.DateTimeField(null=True, blank=True, verbose_name="Ngày duyệt cấp Khoa")

    # Phê duyệt cấp Lãnh đạo phòng (LĐP)
    nguoi_duyet_diem = models.ForeignKey(User, on_delete=models.SET_NULL, related_name='tui_phach_da_duyet', null=True, blank=True, verbose_name="Người duyệt cấp LĐP")
    ngay_duyet_diem = models.DateTimeField(null=True, blank=True, verbose_name="Ngày duyệt cấp LĐP")

    class Meta:
        indexes = [
            models.Index(fields=['trang_thai'], name='idx_tuiphach_trangthai'),
        ]

    def __str__(self):
        return self.ma_tui


class MaPhach(TimestampMixin):
    ma_phach = models.CharField(max_length=50, primary_key=True)
    tui_phach = models.ForeignKey(TuiPhach, on_delete=models.CASCADE, related_name='danh_sach_phach')
    thi_sinh = models.OneToOneField(DanhSachThiSinh, on_delete=models.CASCADE, related_name='ma_phach', null=True, blank=True)
    trang_thai = models.CharField(max_length=50, default='MoiTao')

    def __str__(self):
        return self.ma_phach


class DiemThi(TimestampMixin):
    ma_phach = models.ForeignKey(MaPhach, on_delete=models.CASCADE, related_name='diem_thi')
    lan_cham = models.PositiveIntegerField()
    diem = models.DecimalField(max_digits=4, decimal_places=2, null=True, blank=True)
    can_bo = models.ForeignKey(GiangVien, on_delete=models.PROTECT, related_name='diem_thi_da_cham')
    nguoi_nhap = models.ForeignKey(User, on_delete=models.SET_NULL, related_name='diem_thi_da_nhap', null=True, blank=True, verbose_name="Người nhập điểm")

    class Meta:
        unique_together = ('ma_phach', 'lan_cham')


class DoiSoatDiem(TimestampMixin):
    ma_phach = models.OneToOneField(MaPhach, on_delete=models.CASCADE, primary_key=True, related_name='doi_soat')
    diem_cuoi_cung = models.DecimalField(max_digits=4, decimal_places=2, null=True, blank=True, verbose_name="Điểm cuối cùng")
    nguoi_doi_soat = models.ForeignKey(User, on_delete=models.SET_NULL, related_name='doi_soat_da_thuc_hien', null=True, blank=True, verbose_name="Người đối soát")
    ngay_doi_soat = models.DateTimeField(null=True, blank=True, verbose_name="Ngày đối soát")
    trang_thai = models.CharField(max_length=50, default='ChuaDoiSoat')

    def _source_score(self, attempt):
        return next((row.diem for row in self.ma_phach.diem_thi.all()
                     if row.lan_cham == attempt), None)

    @property
    def diem_lan_1(self):
        return self._source_score(1)

    @property
    def diem_lan_2(self):
        return self._source_score(2)

    @property
    def chenh_lech(self):
        if self.diem_lan_1 is None or self.diem_lan_2 is None:
            return None
        from decimal import Decimal
        return abs(Decimal(str(self.diem_lan_1)) - Decimal(str(self.diem_lan_2)))


class PhanCongChamThi(TimestampMixin):
    LOAI_PHAN_CONG_CHOICES = (
        ('ChamChinh', 'Chấm thi chính'),
        ('PhucKhao', 'Chấm phúc khảo'),
    )
    tui_phach = models.ForeignKey(TuiPhach, on_delete=models.CASCADE, related_name='phan_cong_cham', null=True, blank=True)
    don_phuc_khao = models.ForeignKey('DonPhucKhao', on_delete=models.CASCADE, related_name='phan_cong_cham', null=True, blank=True)
    giang_vien = models.ForeignKey(GiangVien, on_delete=models.CASCADE, related_name='phan_cong_cham')
    loai_phan_cong = models.CharField(max_length=50, choices=LOAI_PHAN_CONG_CHOICES, default='ChamChinh', verbose_name="Loại phân công")
    vai_tro = models.CharField(max_length=50)
    trang_thai = models.CharField(max_length=50, default='ChuaCham')
    ngay_phan_cong = models.DateTimeField(auto_now_add=True, null=True, blank=True)

    class Meta:
        verbose_name = "Phân công Chấm thi"
        verbose_name_plural = "Phân công Chấm thi"

    def __str__(self):
        return f"{self.giang_vien} - {self.loai_phan_cong} ({self.vai_tro})"


# ===================================================================
# 7. HANDOVER MODELS: Quy trình giao nhận đồ sau thi/chấm thi
# ===================================================================

class PhieuGiaoNhan(models.Model):
    LOAI_PHIEU_CHOICES = (
        ('TKT_TO_TKCT', 'TKT bàn giao bài thi gốc cho Thư ký'),
        ('TKCT_TO_TKT', 'Thư ký trả bài thi (đã rọc phách) về TKT'),
        ('TKT_TO_DVCM', 'TKT bàn giao túi phách cho ĐVCM'),
        ('DVCM_TO_GV', 'ĐVCM bàn giao túi phách cho Giảng viên'),
        ('GV_TO_DVCM', 'Giảng viên trả túi phách (đã chấm) cho ĐVCM'),
        ('DVCM_TO_TKT', 'ĐVCM trả túi phách (đã có điểm) về TKT'),
        ('DVCM_TO_TKT_PHUC_KHAO', 'ĐVCM trả hồ sơ phúc khảo về TKT'),
        ('TKT_TO_PK', 'TKT bàn giao hồ sơ phúc khảo cho ĐVCM'),
        ('TKT_TO_DVCM_PHUC_KHAO', 'TKT bàn giao hồ sơ phúc khảo cho ĐVCM'),
    )
    STATUS_CHOICES = (
        ('ChoXacNhan', 'Chờ xác nhận'),
        ('DaXacNhan', 'Đã xác nhận'),
        ('DaHoanTat', 'Đã hoàn tất'),
        ('DaHuy', 'Đã hủy'),
    )
    ma_phieu = models.CharField(max_length=50, primary_key=True)
    nguoi_giao = models.ForeignKey(User, on_delete=models.PROTECT, related_name='phieu_giao_set')
    nguoi_nhan = models.ForeignKey(User, on_delete=models.PROTECT, related_name='phieu_nhan_set')
    ngay_giao = models.DateTimeField(auto_now_add=True)
    loai_phieu = models.CharField(max_length=50, choices=LOAI_PHIEU_CHOICES)
    bien_ban_giao_nhan = models.FileField(storage=private_upload_storage, upload_to='handover/%Y/%m/', null=True, blank=True, verbose_name="Biên bản giao nhận (đã ký)")
    log_xac_nhan = models.TextField(null=True, blank=True)
    trang_thai = models.CharField(max_length=50, choices=STATUS_CHOICES, default='ChoXacNhan')
    ghi_chu = models.TextField(null=True, blank=True, verbose_name="Ghi chú")

    # Trường xác nhận bên nhận
    nguoi_xac_nhan = models.ForeignKey(User, on_delete=models.SET_NULL, related_name='phieu_xac_nhan_set', null=True, blank=True, verbose_name="Người xác nhận")
    ngay_xac_nhan = models.DateTimeField(null=True, blank=True, verbose_name="Ngày xác nhận")
    updated_at = models.DateTimeField(auto_now=True, verbose_name="Cập nhật lần cuối")

    class Meta:
        indexes = [
            models.Index(fields=['loai_phieu', 'trang_thai'], name='idx_pgn_loai_tt'),
        ]

    def __str__(self):
        return self.ma_phieu


class ChiTietGiaoNhan(models.Model):
    phieu = models.ForeignKey(PhieuGiaoNhan, on_delete=models.CASCADE, related_name='chi_tiet')
    tui_phach = models.ForeignKey(TuiPhach, on_delete=models.CASCADE, related_name='giao_nhan_chi_tiet', null=True, blank=True)
    lich_thi = models.ForeignKey(LichThi, on_delete=models.CASCADE, related_name='giao_nhan_chi_tiet', null=True, blank=True)
    don_phuc_khao = models.ForeignKey('DonPhucKhao', on_delete=models.CASCADE, related_name='giao_nhan_chi_tiet', null=True, blank=True)
    tinh_trang = models.CharField(max_length=255, null=True, blank=True)


# ===================================================================
# 8. APPEAL & CONFIG MODELS: Phúc khảo và Điểm thành phần
# ===================================================================

class DonPhucKhao(models.Model):
    su_kien = models.OneToOneField('SuKienCongSinhVien', on_delete=models.PROTECT, null=True, blank=True,
                                   related_name='don_phuc_khao')
    requires_custody = models.BooleanField(default=False, editable=False)
    nguoi_tiep_nhan = models.ForeignKey(User, on_delete=models.PROTECT, null=True, blank=True,
                                       related_name='don_da_tiep_nhan')
    thoi_diem_nop = models.DateTimeField(null=True, blank=True)
    ma_don = models.CharField(max_length=50, primary_key=True)
    # These three references are fallbacks for legacy cases without a linked paper.
    # When the paper exists, its roster entry is the single source of identity/schedule.
    sinh_vien = models.ForeignKey(SinhVien, on_delete=models.CASCADE, related_name='don_phuc_khao', null=True, blank=True)
    hoc_phan = models.ForeignKey(HocPhan, on_delete=models.SET_NULL, related_name='don_phuc_khao', null=True, blank=True)
    lich_thi = models.ForeignKey(LichThi, on_delete=models.CASCADE, related_name='don_phuc_khao', null=True, blank=True)
    ma_phach = models.ForeignKey(MaPhach, on_delete=models.PROTECT, related_name='don_phuc_khao', null=True, blank=True)

    diem_goc = models.DecimalField(max_digits=4, decimal_places=2, null=True, blank=True)
    diem_phuc_khao_1 = models.DecimalField(max_digits=4, decimal_places=2, null=True, blank=True)
    diem_phuc_khao_2 = models.DecimalField(max_digits=4, decimal_places=2, null=True, blank=True)
    diem_phuc_khao_cuoi = models.DecimalField(max_digits=4, decimal_places=2, null=True, blank=True)
    ly_do = models.TextField(blank=True, default='')
    file_bien_ban = models.CharField(max_length=255, null=True, blank=True)
    trang_thai = models.CharField(max_length=50, default='ChoXuLy')
    nguoi_duyet = models.ForeignKey(User, on_delete=models.SET_NULL, related_name='duyet_phuc_khao', null=True, blank=True)
    ngay_tao = models.DateTimeField(auto_now_add=True, null=True, blank=True)
    ngay_duyet = models.DateTimeField(null=True, blank=True)
    ngay_rut_bai = models.DateTimeField(null=True, blank=True, verbose_name="Ngày rút bài thi")
    ngay_hoan_thanh = models.DateTimeField(null=True, blank=True, verbose_name="Ngày hoàn thành PK")
    ngay_cong_bo = models.DateTimeField(null=True, blank=True, verbose_name="Ngày công bố kết quả PK")
    nguoi_cong_bo = models.ForeignKey(User, on_delete=models.SET_NULL, related_name='cong_bo_phuc_khao', null=True, blank=True)
    noi_dung_cong_bo = models.TextField(blank=True, default='')
    nguoi_cham_phuc_khao = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='don_phuc_khao_duoc_cham')
    nhan_xet_phuc_khao = models.TextField(blank=True, default='')
    updated_at = models.DateTimeField(auto_now=True, verbose_name="Cập nhật lần cuối")

    class Meta:
        constraints = [
            models.CheckConstraint(condition=models.Q(sinh_vien__isnull=False) | models.Q(ma_phach__isnull=False),
                                   name='appeal_has_identity_source'),
            models.CheckConstraint(condition=models.Q(requires_custody=False) | models.Q(ma_phach__isnull=False),
                                   name='appeal_custody_requires_code'),
            models.UniqueConstraint(fields=['ma_phach'], condition=models.Q(requires_custody=True),
                                    name='one_custody_appeal_per_code'),
        ]
        indexes = [
            models.Index(fields=['trang_thai'], name='idx_donpk_trangthai'),
        ]

    @property
    def bai_thi(self):
        return self.ma_phach.thi_sinh if self.ma_phach_id else None

    @property
    def bai_thi_id(self):
        return self.ma_phach.thi_sinh_id if self.ma_phach_id else None

    @property
    def effective_sinh_vien(self):
        paper = self.bai_thi
        return paper.sinh_vien if paper else self.sinh_vien

    @property
    def effective_sinh_vien_id(self):
        paper = self.bai_thi
        return paper.sinh_vien_id if paper else self.sinh_vien_id

    @property
    def effective_lich_thi(self):
        paper = self.bai_thi
        return paper.lich_thi if paper else self.lich_thi

    @property
    def effective_lich_thi_id(self):
        paper = self.bai_thi
        return paper.lich_thi_id if paper else self.lich_thi_id

    @property
    def effective_hoc_phan(self):
        exam = self.effective_lich_thi
        if exam and exam.lop_hp_id:
            return exam.lop_hp.hoc_phan
        if self.ma_phach_id and self.ma_phach.tui_phach.hoc_phan_id:
            return self.ma_phach.tui_phach.hoc_phan
        return self.hoc_phan

    @property
    def effective_hoc_phan_id(self):
        exam = self.effective_lich_thi
        if exam and exam.lop_hp_id:
            return exam.lop_hp.hoc_phan_id
        if self.ma_phach_id and self.ma_phach.tui_phach.hoc_phan_id:
            return self.ma_phach.tui_phach.hoc_phan_id
        return self.hoc_phan_id

    def save(self, *args, **kwargs):
        from django.core.exceptions import ValidationError
        paper = self.bai_thi
        exam = paper.lich_thi if paper else self.lich_thi
        exam_course_id = exam.lop_hp.hoc_phan_id if exam and exam.lop_hp_id else None
        bag_course_id = self.ma_phach.tui_phach.hoc_phan_id if self.ma_phach_id else None
        if exam_course_id and bag_course_id and exam_course_id != bag_course_id:
            raise ValidationError({'ma_phach': 'Mã phách và lịch thi thuộc hai học phần khác nhau.'})
        source_course_id = exam_course_id or bag_course_id
        normalized = set()
        if paper:
            if self.sinh_vien_id and self.sinh_vien_id != paper.sinh_vien_id:
                raise ValidationError({'sinh_vien': 'Sinh viên không khớp bài thi.'})
            if self.lich_thi_id and self.lich_thi_id != paper.lich_thi_id:
                raise ValidationError({'lich_thi': 'Lịch thi không khớp bài thi.'})
            if self.sinh_vien_id:
                self.sinh_vien = None
                normalized.add('sinh_vien')
            if self.lich_thi_id:
                self.lich_thi = None
                normalized.add('lich_thi')
        elif not self.sinh_vien_id:
            raise ValidationError({'sinh_vien': 'Đơn chưa có sinh viên hoặc bài thi liên kết.'})
        if source_course_id:
            if self.hoc_phan_id and self.hoc_phan_id != source_course_id:
                raise ValidationError({'hoc_phan': 'Học phần không khớp nguồn bài thi/lịch thi.'})
            if self.hoc_phan_id:
                self.hoc_phan = None
                normalized.add('hoc_phan')
        if self.requires_custody:
            if not paper:
                raise ValidationError({'ma_phach': 'Hồ sơ giao nhận cần mã phách gắn với bài thi.'})
        if kwargs.get('update_fields') is not None and normalized:
            kwargs['update_fields'] = set(kwargs['update_fields']) | normalized
        return super().save(*args, **kwargs)



class CauHinhDiemHocPhan(models.Model):
    LOAI_DIEM_CHOICES = (
        ('ThanhPhan', 'Điểm thành phần'),
        ('CuoiKy', 'Điểm thi cuối kỳ'),
    )
    HINH_THUC_XEP_LOAI_CHOICES = (
        ('TheoMuc', 'Xếp loại theo mức A/B/C/D/F'),
        ('ChiDat', 'Chỉ yêu cầu đạt'),
    )
    hoc_phan = models.ForeignKey(HocPhan, on_delete=models.CASCADE, related_name='cau_hinh_diem')
    ten_cot_diem = models.CharField(max_length=255)
    trong_so = models.DecimalField(max_digits=5, decimal_places=2)
    loai_diem = models.CharField(max_length=20, choices=LOAI_DIEM_CHOICES, default='ThanhPhan')
    ma_quy_che_dao_tao = models.CharField(max_length=100, blank=True, default='', verbose_name="Mã quy chế áp dụng")
    danh_gia_tu_xa = models.BooleanField(default=False, verbose_name="Đánh giá từ xa")
    thang_diem_toi_da = models.DecimalField(max_digits=9, decimal_places=2, default=10, verbose_name="Điểm tối đa của cột")
    so_chu_so_thap_phan = models.PositiveSmallIntegerField(default=2, verbose_name="Số chữ số thập phân cho phép")
    hinh_thuc_xep_loai = models.CharField(max_length=20, choices=HINH_THUC_XEP_LOAI_CHOICES, blank=True, default='')
    la_do_an_khoa_luan = models.BooleanField(default=False, verbose_name="Là đồ án/khóa luận tốt nghiệp")
    thoi_gian_mo_cong = models.DateTimeField(null=True, blank=True)
    thoi_gian_khoa_cong = models.DateTimeField(null=True, blank=True)

    class Meta:
        unique_together = ('hoc_phan', 'ma_quy_che_dao_tao', 'ten_cot_diem')


class DiemThanhPhan(models.Model):
    sinh_vien = models.ForeignKey(SinhVien, on_delete=models.CASCADE, related_name='diem_thanh_phan')
    lop_hp = models.ForeignKey(LopHocPhan, on_delete=models.CASCADE, related_name='diem_thanh_phan')
    cau_hinh = models.ForeignKey(CauHinhDiemHocPhan, on_delete=models.CASCADE, related_name='diem_thanh_phan')
    diem = models.DecimalField(max_digits=12, decimal_places=4)

    class Meta:
        unique_together = ('sinh_vien', 'lop_hp', 'cau_hinh')


class LichSuDiemThanhPhan(models.Model):
    diem_thanh_phan = models.ForeignKey(DiemThanhPhan, on_delete=models.PROTECT, related_name='lich_su')
    diem_cu = models.DecimalField(max_digits=12, decimal_places=4, null=True)
    diem_moi = models.DecimalField(max_digits=12, decimal_places=4)
    nguoi_sua = models.ForeignKey(User, on_delete=models.PROTECT)
    thoi_diem = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ('-pk',)


class ComponentSheet(models.Model):
    course = models.OneToOneField(LopHocPhan, on_delete=models.PROTECT, related_name='component_sheet')
    revision = models.PositiveIntegerField(default=0)
    sealed_at = models.DateTimeField(null=True, blank=True)
    sealed_by = models.ForeignKey(User, null=True, on_delete=models.PROTECT, related_name='+')
    draft = models.JSONField(default=list)
    draft_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, related_name='+')
    draft_at = models.DateTimeField(null=True)
    reopened_by_request = models.ForeignKey('ComponentUnlock', null=True, on_delete=models.PROTECT, related_name='+')


class ComponentUnlock(models.Model):
    sheet = models.ForeignKey(ComponentSheet, on_delete=models.PROTECT, related_name='requests')
    requested_by = models.ForeignKey(User, on_delete=models.PROTECT, related_name='+')
    requested_at = models.DateTimeField(auto_now_add=True)
    reason = models.TextField()
    status = models.CharField(max_length=12, choices=[('PENDING', 'Chờ duyệt'), ('APPROVED', 'Đã mở'), ('REJECTED', 'Từ chối')], default='PENDING')
    reviewed_by = models.ForeignKey(User, null=True, on_delete=models.PROTECT, related_name='+')
    reviewed_at = models.DateTimeField(null=True)
    decision_note = models.TextField(blank=True)
    columns = models.JSONField(default=list)

    class Meta:
        ordering = ('-pk',)
        constraints = [models.UniqueConstraint(fields=['sheet'], condition=models.Q(status='PENDING'),
                                                name='unique_pending_component_unlock')]


class BangDiemHocPhan(models.Model):
    STATUS_CHOICES = (
        ('ChoDuyet', 'Chờ phê duyệt'),
        ('DaDuyet', 'Đã phê duyệt'),
    )
    lop_hp = models.ForeignKey(LopHocPhan, on_delete=models.PROTECT, related_name='bang_diem_tong_ket')
    sinh_vien = models.ForeignKey(SinhVien, on_delete=models.PROTECT, related_name='bang_diem_hoc_phan')
    diem_tong_ket = models.DecimalField(max_digits=4, decimal_places=2)
    xep_loai_diem = models.CharField(max_length=20, blank=True, default='')
    chi_tiet_tinh_diem = models.JSONField(default=dict)
    ma_quy_che_dao_tao = models.CharField(max_length=100)
    trang_thai = models.CharField(max_length=20, choices=STATUS_CHOICES, default='ChoDuyet', db_index=True)
    nguoi_tong_hop = models.ForeignKey(User, on_delete=models.PROTECT, related_name='bang_diem_da_tong_hop')
    ngay_tong_hop = models.DateTimeField(default=timezone.now)
    nguoi_duyet = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='bang_diem_hoc_phan_da_duyet')
    ngay_duyet = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=('lop_hp', 'sinh_vien'), name='uniq_bang_diem_sv_lop_hp')]


class HoSoVangThi(models.Model):
    """Hồ sơ xét lý do vắng thi; đợt thi thay thế chỉ được gắn sau khi được duyệt."""
    STATUS_CHOICES = (
        ('ChoDuyet', 'Chờ xét duyệt'),
        ('ChapNhan', 'Chấp nhận lý do'),
        ('TuChoi', 'Từ chối lý do'),
        ('DaBoTriDotKhac', 'Đã bố trí đợt đánh giá khác'),
    )
    FILING_TYPE_CHOICES = (
        ('TruocKyThi', 'Đăng ký trước ngày thi'),
        ('DotXuat', 'Hồ sơ vắng đột xuất'),
    )
    danh_sach_thi_sinh = models.OneToOneField(DanhSachThiSinh, on_delete=models.CASCADE, related_name='ho_so_vang_thi')
    ly_do = models.TextField()
    hinh_thuc_nop = models.CharField(max_length=20, choices=FILING_TYPE_CHOICES, default='DotXuat', db_index=True)
    han_nop_ho_so = models.DateField(null=True, blank=True, db_index=True, verbose_name='Hạn nộp hồ sơ')
    han_nop_ho_so_dieu_chinh = models.BooleanField(default=False, verbose_name='Hạn nộp đã được điều chỉnh')
    ly_do_dieu_chinh_han = models.TextField(blank=True, default='')
    tep_minh_chung = models.CharField(max_length=255, blank=True, default='')
    tep_minh_chung_file = models.FileField(storage=private_upload_storage, upload_to='absence_evidence/%Y/%m/', blank=True, null=True)
    trang_thai = models.CharField(max_length=30, choices=STATUS_CHOICES, default='ChoDuyet', db_index=True)
    ghi_chu_xet_duyet = models.TextField(blank=True, default='')
    nguoi_tao = models.ForeignKey(User, on_delete=models.PROTECT, related_name='ho_so_vang_thi_da_tao')
    nguoi_xet_duyet = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='ho_so_vang_thi_da_xet')
    ngay_tao = models.DateTimeField(auto_now_add=True)
    ngay_xet_duyet = models.DateTimeField(null=True, blank=True)
    lich_thi_thay_the = models.ForeignKey(LichThi, on_delete=models.SET_NULL, null=True, blank=True, related_name='ho_so_vang_thi_thay_the')
    thi_sinh_thay_the = models.OneToOneField(DanhSachThiSinh, on_delete=models.SET_NULL, null=True, blank=True, related_name='ho_so_vang_thi_goc')

    class Meta:
        ordering = ('-ngay_tao',)


class NgayNghiLe(models.Model):
    ngay = models.DateField(unique=True, db_index=True)
    ten_ngay_nghi = models.CharField(max_length=255)
    can_cu = models.URLField(max_length=500, blank=True, default='', help_text='Nguồn lịch nghỉ chính thức của trường/cơ quan có thẩm quyền.')
    ghi_chu = models.TextField(blank=True, default='')

    class Meta:
        ordering = ('ngay',)
        verbose_name = 'Ngày nghỉ trong lịch khảo thí'
        verbose_name_plural = 'Ngày nghỉ trong lịch khảo thí'

    def __str__(self):
        return f'{self.ngay:%d/%m/%Y} · {self.ten_ngay_nghi}'


# ===================================================================
# 9. SYSTEM CONFIGS, LOGS & COMPATIBILITY
# ===================================================================

class AuditLog(models.Model):
    timestamp = models.DateTimeField(auto_now_add=True)
    actor = models.ForeignKey(User, on_delete=models.PROTECT, related_name='audit_logs')
    action = models.TextField()
    ip_address = models.CharField(max_length=50, null=True, blank=True)


class PhienBanCotDiem(models.Model):
    ma_phien_ban = models.CharField(max_length=50, primary_key=True)
    ten_phien_ban = models.CharField(max_length=255)
    thoi_gian_ap_dung = models.DateTimeField(blank=True, null=True)
    thoi_gian_ket_thuc = models.DateTimeField(blank=True, null=True)
    thoi_gian_cong_bo = models.DateTimeField(blank=True, null=True)
    trang_thai = models.CharField(default='ApDung', max_length=50)
    ma_hoc_phan = models.ForeignKey(HocPhan, on_delete=models.CASCADE)

    def __str__(self):
        return self.ten_phien_ban


class QuyetToanThuLao(TimestampMixin):
    ma_quyet_toan = models.CharField(max_length=50, primary_key=True)
    ky_thi = models.ForeignKey(KyThi, on_delete=models.CASCADE, related_name='quyet_toan_thu_lao')
    tong_so_ca = models.PositiveIntegerField(default=0)
    tong_so_gio = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    tong_tien = models.DecimalField(max_digits=15, decimal_places=2, default=0)
    nguoi_duyet = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    ngay_duyet = models.DateTimeField(null=True, blank=True)
    
    def __str__(self):
        return self.ma_quyet_toan


class CauHinhHeThong(models.Model):
    key = models.CharField(max_length=100, primary_key=True)
    value = models.TextField(blank=True, null=True)
    nguoi_cap_nhat = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    ngay_cap_nhat = models.DateTimeField(auto_now=True)

    def __str__(self):
        return self.key


class CauHinhPhucKhao(models.Model):
    ma_cau_hinh = models.CharField(max_length=50, primary_key=True)
    thoi_gian_mo_cong = models.DateTimeField(blank=True, null=True)
    thoi_gian_khoa_cong = models.DateTimeField(blank=True, null=True)
    han_chot_cham = models.DateTimeField(blank=True, null=True)
    trang_thai = models.CharField(default='KichHoat', max_length=50)
    ma_hoc_phan = models.ForeignKey(HocPhan, on_delete=models.CASCADE)

    def __str__(self):
        return self.ma_cau_hinh


class CauHinhThoiGianDotThi(models.Model):
    """Cấu hình mốc thời gian Nhập điểm, Công bố điểm & Phúc khảo theo Năm học - Học kỳ - Đợt thi (Đã chuẩn hóa & Liên kết CSDL)"""
    nam_hoc = models.CharField(max_length=20, db_index=True, verbose_name="Năm học")
    hoc_ky = models.CharField(max_length=20, db_index=True, verbose_name="Học kỳ")
    dot_thi = models.CharField(max_length=20, db_index=True, verbose_name="Đợt thi")

    # Mốc thời gian Nhập & Công bố điểm
    tg_bat_dau_nhap = models.DateTimeField(null=True, blank=True, verbose_name="Bắt đầu nhập điểm")
    tg_khoa_cong_nhap = models.DateTimeField(null=True, blank=True, verbose_name="Khóa cổng nhập điểm")
    tg_cong_bo_diem = models.DateTimeField(null=True, blank=True, verbose_name="Tự động công bố điểm")

    # Mốc thời gian Phúc khảo
    tg_mo_nhan_don_pk = models.DateTimeField(null=True, blank=True, verbose_name="Mở cổng nhận đơn PK")
    tg_khoa_nhan_don_pk = models.DateTimeField(null=True, blank=True, verbose_name="Khóa cổng nhận đơn PK")
    han_chot_cham_pk = models.DateTimeField(null=True, blank=True, verbose_name="Hạn chốt chấm PK")

    # Mốc thời gian bổ sung CVHT
    tg_nop_de_thi = models.DateTimeField(null=True, blank=True, verbose_name="Hạn nộp đề thi")
    tg_nhap_diem_tp = models.DateTimeField(null=True, blank=True, verbose_name="Hạn nhập điểm thành phần")
    tg_cau_hinh_trong_so = models.DateTimeField(null=True, blank=True, verbose_name="Hạn cấu hình trọng số")
    tg_chot_dieu_kien_thi = models.DateTimeField(null=True, blank=True, verbose_name="Hạn chốt điều kiện dự thi")
    tg_chot_quy_doi = models.DateTimeField(null=True, blank=True, verbose_name="Hạn chốt quy đổi")

    is_locked = models.BooleanField(default=False, db_index=True, verbose_name="Khóa chỉnh sửa")
    ngay_cap_nhat = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ('nam_hoc', 'hoc_ky', 'dot_thi')
        indexes = [
            models.Index(fields=['nam_hoc', 'hoc_ky', 'dot_thi'], name='idx_cauhinh_nam_hk_dot'),
            models.Index(fields=['is_locked'], name='idx_cauhinh_locked'),
        ]
        ordering = ['-nam_hoc', 'hoc_ky', 'dot_thi']
        verbose_name = "Cấu hình Thời gian Đợt thi"
        verbose_name_plural = "Cấu hình Thời gian Đợt thi"

    def __str__(self):
        return f"{self.nam_hoc} - {self.hoc_ky} - {self.dot_thi}"


class SuKienCongSinhVien(models.Model):
    """Bản tin gốc từ cổng ngoài, độc lập với quyết định nghiệp vụ của TKT."""
    ma_su_kien = models.CharField(primary_key=True, max_length=100)
    ma_sinh_vien = models.CharField(max_length=50, db_index=True)
    ma_lich_thi = models.CharField(max_length=50, blank=True)
    loai_thao_tac = models.CharField(max_length=100)
    noi_dung = models.TextField(max_length=4000)
    thoi_diem = models.DateTimeField()
    ngay_nhan = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ('-ngay_nhan', 'ma_su_kien')


class ExamArchive(models.Model):
    exam = models.ForeignKey(KyThi, on_delete=models.PROTECT, related_name='archives')
    closed_at = models.DateTimeField(auto_now_add=True)
    closed_by = models.ForeignKey(User, on_delete=models.PROTECT, related_name='exam_closures')
    note = models.TextField(blank=True)
    snapshot = models.JSONField()
    reopened_at = models.DateTimeField(null=True, blank=True)
    reopened_by = models.ForeignKey(User, on_delete=models.PROTECT, related_name='exam_reopenings', null=True, blank=True)
    reason = models.TextField(blank=True)

    class Meta:
        ordering = ('-pk',)
        constraints = [
            models.UniqueConstraint(fields=['exam'], condition=models.Q(reopened_at__isnull=True),
                                    name='one_open_archive_per_exam')
        ]


class GradeVersion(models.Model):
    total = models.ForeignKey(BangDiemHocPhan, on_delete=models.PROTECT, related_name='versions')
    snapshot = models.JSONField()
    event = models.CharField(max_length=150)
    actor = models.ForeignKey(User, on_delete=models.PROTECT, null=True)
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ('-pk',)


class GradeAdjustment(models.Model):
    base = models.ForeignKey(GradeVersion, on_delete=models.PROTECT, related_name='changes')
    proposed = models.JSONField(default=dict)
    reason = models.CharField(max_length=500)
    requested_by = models.ForeignKey(User, on_delete=models.PROTECT, null=True, related_name='+')
    appeal = models.ForeignKey(DonPhucKhao, null=True, on_delete=models.PROTECT)
    status = models.CharField(max_length=20, default='PENDING')
    created_at = models.DateTimeField(auto_now_add=True)
    reviewed_by = models.ForeignKey(User, on_delete=models.PROTECT, null=True, related_name='+')
    reviewed_at = models.DateTimeField(null=True)
    note = models.CharField(max_length=500, blank=True)

    class Meta:
        ordering = ('-pk',)
        constraints = [models.UniqueConstraint(fields=['base'], condition=models.Q(status__in=['PENDING','BLOCKED']), name='one_open_grade_change')]


class GradePublication(models.Model):
    version = models.OneToOneField(GradeVersion, on_delete=models.PROTECT, related_name='publication')
    payload = models.JSONField()
    published_by = models.ForeignKey(User, on_delete=models.PROTECT)
    published_at = models.DateTimeField(auto_now_add=True)
    acknowledged_at = models.DateTimeField(null=True)
    receipt = models.CharField(max_length=200, blank=True)


class SemesterArchive(models.Model):
    year = models.CharField(max_length=20)
    term = models.CharField(max_length=20)
    snapshot = models.JSONField()
    digest = models.CharField(max_length=64)
    closed_by = models.ForeignKey(User, on_delete=models.PROTECT, related_name='+')
    closed_at = models.DateTimeField(auto_now_add=True)
    note = models.CharField(max_length=500)
    reopened_by = models.ForeignKey(User, null=True, on_delete=models.PROTECT, related_name='+')
    reopened_at = models.DateTimeField(null=True)
    reason = models.CharField(max_length=500, blank=True)

    class Meta:
        ordering = ('-pk',)
        constraints = [models.UniqueConstraint(fields=['year', 'term'],
            condition=models.Q(reopened_at__isnull=True), name='one_closed_semester')]


class DeadlineState(models.Model):
    key = models.CharField(max_length=64)
    owner = models.ForeignKey(User, on_delete=models.CASCADE, null=True, related_name='+')
    actor = models.ForeignKey(User, on_delete=models.PROTECT, related_name='+')
    state = models.CharField(max_length=12)
    until = models.DateTimeField(null=True)
    updated = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=['key','owner'],name='unique_personal_deadline'),
            models.UniqueConstraint(fields=['key'],condition=models.Q(owner__isnull=True),name='unique_global_deadline'),
        ]


class AccessEvent(models.Model):
    actor = models.ForeignKey(User, on_delete=models.PROTECT, related_name='+')
    role = models.CharField(max_length=10)
    endpoint = models.CharField(max_length=160)
    method = models.CharField(max_length=12)
    status = models.PositiveSmallIntegerField()
    at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ('-pk',)
