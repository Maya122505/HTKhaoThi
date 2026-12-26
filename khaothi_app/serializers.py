from rest_framework import serializers
from .services.handover_files import receipt_attachment
from .models import (
    KyThi, CaThi, HocPhan, TuiPhach, MaPhach, PhieuGiaoNhan, DonPhucKhao, User,
    LichThi, ChiTietGiaoNhan, TuiBaiThi, GiangVien, PhienBanCotDiem, CauHinhPhucKhao,
    PhanCongCoiThi, QuyetToanThuLao, CauHinhHeThong
)

class UserSerializer(serializers.ModelSerializer):
    class Meta:
        model = User
        fields = ['id', 'username', 'full_name', 'role']

class KyThiSerializer(serializers.ModelSerializer):
    ca_thi_count = serializers.SerializerMethodField()

    def get_ca_thi_count(self, obj):
        return obj.shift_count if hasattr(obj, 'shift_count') else obj.ca_thi.count()

    @classmethod
    def listing(cls):
        from django.db.models import Count
        return cls(KyThi.objects.annotate(shift_count=Count('ca_thi')), many=True).data
    class Meta:
        model = KyThi
        fields = '__all__'

class CaThiSerializer(serializers.ModelSerializer):
    class Meta:
        model = CaThi
        fields = '__all__'

class HocPhanSerializer(serializers.ModelSerializer):
    khoa = serializers.PrimaryKeyRelatedField(source='effective_khoa', read_only=True)
    class Meta:
        model = HocPhan
        fields = ['ma_hoc_phan', 'ma_hp', 'ten_hoc_phan', 'so_tin_chi', 'khoa', 'bo_mon']

class LichThiSerializer(serializers.ModelSerializer):
    so_luong_bai = serializers.ReadOnlyField(source='tui_bai_thi.so_luong_bai', default=None)
    lop_hp = serializers.StringRelatedField()
    ten_hoc_phan = serializers.CharField(source='lop_hp.hoc_phan.ten_hoc_phan', read_only=True, default='')
    ca_thi = serializers.StringRelatedField()
    phong_thi = serializers.StringRelatedField()
    ngay_thi = serializers.DateField(source='ca_thi.ngay_thi', read_only=True)

    class Meta:
        model = LichThi
        fields = ['ma_lich_thi', 'lop_hp', 'ten_hoc_phan', 'ca_thi', 'phong_thi', 'ngay_thi', 'so_luong_sv', 'so_luong_bai', 'trang_thai_bai_thi']

class TuiBaiThiSerializer(serializers.ModelSerializer):
    lich_thi = LichThiSerializer(read_only=True)

    class Meta:
        model = TuiBaiThi
        fields = ['ma_tui_bai', 'lich_thi', 'so_luong_bai', 'trang_thai']

class TuiPhachSerializer(serializers.ModelSerializer):
    faculty_id = serializers.ReadOnlyField(source='hoc_phan.effective_khoa_id', default=None)
    hoc_phan = serializers.StringRelatedField()
    trang_thai = serializers.CharField(source='get_trang_thai_display')

    class Meta:
        model = TuiPhach
        fields = ['ma_tui', 'hoc_phan', 'so_luong_bai', 'trang_thai', 'faculty_id']

class GiangVienSerializer(serializers.ModelSerializer):
    khoa = serializers.StringRelatedField(source='effective_khoa')

    class Meta:
        model = GiangVien
        fields = ['ma_giang_vien', 'ho_ten', 'khoa']

class PhanCongCoiThiSerializer(serializers.ModelSerializer):
    can_bo = GiangVienSerializer(read_only=True)
    lich_thi = LichThiSerializer(read_only=True)

    class Meta:
        model = PhanCongCoiThi
        fields = '__all__'

class MaPhachSerializer(serializers.ModelSerializer):
    class Meta:
        model = MaPhach
        fields = '__all__'

class ChiTietGiaoNhanSerializer(serializers.ModelSerializer):
    tui_phach = TuiPhachSerializer(read_only=True)
    lich_thi = LichThiSerializer(read_only=True)

    class Meta:
        model = ChiTietGiaoNhan
        fields = ['tui_phach', 'lich_thi', 'don_phuc_khao', 'tinh_trang']

class PhieuGiaoNhanSerializer(serializers.ModelSerializer):
    attachment = serializers.SerializerMethodField()
    bien_ban_giao_nhan = serializers.SerializerMethodField()

    def get_attachment(self, obj):
        return receipt_attachment(obj)

    def get_bien_ban_giao_nhan(self, obj):
        attachment = self.get_attachment(obj)
        return attachment['url'] if attachment else None

    nguoi_giao = UserSerializer(read_only=True)
    nguoi_nhan = UserSerializer(read_only=True)
    chi_tiet = ChiTietGiaoNhanSerializer(many=True, read_only=True)
    loai_phieu = serializers.CharField(source='get_loai_phieu_display')
    trang_thai = serializers.CharField(source='get_trang_thai_display')

    class Meta:
        model = PhieuGiaoNhan
        fields = [
            'ma_phieu', 'nguoi_giao', 'nguoi_nhan', 'ngay_giao', 'loai_phieu',
            'attachment', 'bien_ban_giao_nhan', 'log_xac_nhan', 'trang_thai', 'chi_tiet'
        ]

class DonPhucKhaoSerializer(serializers.ModelSerializer):
    bai_thi = serializers.IntegerField(source='bai_thi_id', read_only=True, default=None)
    buoc_xu_ly = serializers.SerializerMethodField()
    tui_phach = serializers.CharField(source='ma_phach.tui_phach_id', read_only=True, default=None)
    tui_bai_thi = serializers.SerializerMethodField()

    def get_tui_bai_thi(self, obj):
        # Follow the actual paper/shift relation, including legacy appeals.
        exam_id = obj.effective_lich_thi_id
        if not exam_id:
            return None
        return TuiBaiThi.objects.filter(lich_thi_id=exam_id).values_list('pk', flat=True).first()

    def get_buoc_xu_ly(self, obj):
        if not obj.requires_custody:
            return 'legacy'
        if not obj.ngay_rut_bai:
            return 'withdraw'
        if not obj.nguoi_cham_phuc_khao_id:
            return 'assign'
        receipts = {ct.phieu.loai_phieu: ct.phieu.trang_thai for ct in obj.giao_nhan_chi_tiet.all()
                    if ct.phieu.trang_thai != 'DaHuy'}
        if 'TKT_TO_DVCM_PHUC_KHAO' not in receipts:
            return 'send'
        if receipts['TKT_TO_DVCM_PHUC_KHAO'] != 'DaHoanTat':
            return 'receive'
        if 'DVCM_TO_TKT_PHUC_KHAO' not in receipts:
            return 'grade'
        return 'approve' if receipts['DVCM_TO_TKT_PHUC_KHAO'] == 'DaHoanTat' else 'return'


    hoc_ky = serializers.CharField(source='effective_lich_thi.ky_thi.hoc_ky', read_only=True, default=None)
    dot_thi = serializers.CharField(source='effective_lich_thi.ky_thi.dot_thi', read_only=True, default=None)
    ma_phach = MaPhachSerializer(read_only=True)
    hoc_phan = serializers.StringRelatedField(source='effective_hoc_phan', read_only=True)
    sinh_vien = serializers.StringRelatedField(source='effective_sinh_vien', read_only=True)
    lich_thi = serializers.PrimaryKeyRelatedField(source='effective_lich_thi', read_only=True)

    class Meta:
        model = DonPhucKhao
        fields = '__all__'

class PhienBanCotDiemSerializer(serializers.ModelSerializer):
    ma_hoc_phan = serializers.StringRelatedField()

    class Meta:
        model = PhienBanCotDiem
        fields = '__all__'

class CauHinhPhucKhaoSerializer(serializers.ModelSerializer):
    ma_hoc_phan = serializers.StringRelatedField()

    class Meta:
        model = CauHinhPhucKhao
        fields = '__all__'


class QuyetToanThuLaoSerializer(serializers.ModelSerializer):
    ky_thi = serializers.StringRelatedField()
    nguoi_duyet = serializers.StringRelatedField()
    class Meta:
        model = QuyetToanThuLao
        fields = '__all__'


class CauHinhHeThongSerializer(serializers.ModelSerializer):
    nguoi_cap_nhat = serializers.StringRelatedField()
    class Meta:
        model = CauHinhHeThong
        fields = '__all__'
