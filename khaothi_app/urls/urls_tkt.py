from django.urls import path
from ..views import views_tkt
from ..views.views_sinh_vien import StudentPortalInboxAPI

app_name = 'tkt'

urlpatterns = [
    path('api/su-kien-sinh-vien/', StudentPortalInboxAPI.as_view(), name='student_portal_inbox'),
    path('api/san-sang/', views_tkt.ExamReadinessAPI.as_view(), name='exam_readiness'),
    path('api/dashboard/', views_tkt.DashboardTKTAPI.as_view(), name='dashboard_data'),
    # 1. Template Rendering Views
    path('', views_tkt.tkt_dashboard_view, name='dashboard'),
    path('ky-thi/', views_tkt.quan_ly_ky_thi_view, name='quan_ly_ky_thi'),
    path('lich-thi/', views_tkt.lap_lich_thi_view, name='lap_lich_thi'),
    path('nhap-diem/', views_tkt.nhap_diem_view, name='nhap_diem'),
    path('phuc-khao/', views_tkt.phuc_khao_view, name='phuc_khao'),
    path('giao-nhan/', views_tkt.giao_nhan_view, name='giao_nhan'),
    path('de-thi/', views_tkt.de_thi_view, name='de_thi'),
    path('can-bo-coi-thi/', views_tkt.can_bo_coi_thi_view, name='can_bo_coi_thi'),

    # 2. API Endpoints for TKT actor
    # API cho Kỳ thi và Ca thi
    path('api/ky-thi/', views_tkt.KyThiAPI.as_view(), name='api_ky_thi'),
    path('api/ca-thi/', views_tkt.CaThiAPI.as_view(), name='api_ca_thi'),

    # API cho Lập lịch thi
    path('api/danh-sach-du-thi/', views_tkt.DanhSachDuThiAPI.as_view(), name='api_danh_sach_du_thi'),
    path('api/lich-thi/', views_tkt.LichThiAPI.as_view(), name='api_lich_thi'),
    path('api/lich-thi/<str:pk>/xac-nhan-nhan-bai/', views_tkt.XacNhanNhanBaiThiAPI.as_view(), name='api_xac_nhan_nhan_bai_thi'),
    path('api/de-thi/', views_tkt.DeThiAPI.as_view(), name='api_de_thi'),
    path('api/de-thi/<str:pk>/workflow/', views_tkt.DeThiWorkflowAPI.as_view(), name='api_de_thi_workflow'),
    path('api/dot-in-sao/', views_tkt.DotInSaoAPI.as_view(), name='api_dot_in_sao'),
    path('api/dot-in-sao/<str:pk>/nhat-ky/', views_tkt.NhatKyInSaoAPI.as_view(), name='api_nhat_ky_in_sao'),

    # API cho Nhập điểm
    path('api/nhap-diem/sbd/', views_tkt.NhapDiemSBDAPI.as_view(), name='api_nhap_diem_sbd'),
    path('api/nhap-diem/phach/', views_tkt.NhapDiemPhachAPI.as_view(), name='api_nhap_diem_phach'),
    path('api/tui-phach/<str:pk>/doi-soat/', views_tkt.DoiSoatDiemAPI.as_view(), name='api_doi_soat_diem'),
    path('api/tui-phach/<str:pk>/ra-soat/', views_tkt.ReviewMismatchAPI.as_view(), name='review_mismatch'),
    path('api/tui-phach/<str:pk>/hoi-phach/', views_tkt.HoiPhachAPI.as_view(), name='api_hoi_phach'),

    # API cho Phúc khảo
    path('api/don-phuc-khao/', views_tkt.DonPhucKhaoAPI.as_view(), name='api_don_phuc_khao'),
    path('api/don-phuc-khao/<str:pk>/', views_tkt.DonPhucKhaoDetailAPI.as_view(), name='api_don_phuc_khao_detail'),

    # API cho Giao nhận
    path('api/giao-nhan-data/', views_tkt.GiaoNhanDataAPI.as_view(), name='api_giao_nhan_data'),
    path('api/phieu-giao-nhan/', views_tkt.PhieuGiaoNhanAPI.as_view(), name='api_phieu_giao_nhan'),
    path('api/phieu-giao-nhan/<str:pk>/xac-nhan/', views_tkt.XacNhanPhieuAPI.as_view(), name='api_xac_nhan_phieu'),
    path('api/phieu-giao-nhan/<str:pk>/tu-choi/', views_tkt.TuChoiPhieuAPI.as_view(), name='api_tu_choi_phieu'),
    
    # API cho Quản lý Cán bộ coi thi
    path('api/bao-cao-gio-coi/', views_tkt.InvigilationReportAPI.as_view(), name='api_bao_cao_gio_coi'),
    path('api/can-bo-coi-thi/', views_tkt.CanBoCoiThiAPI.as_view(), name='api_can_bo_coi_thi'),
]
