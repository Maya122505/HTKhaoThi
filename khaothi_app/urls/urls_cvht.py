from django.urls import path
from khaothi_app.views import views_cvht, views_catalog

app_name = 'cvht'

urlpatterns = [
    # Template View
    path('', views_cvht.cvht_view, name='dashboard'),

    path('api/nguon-du-lieu/', views_catalog.SourceAPI.as_view(), name='catalog_sources'),
    path('api/danh-muc/<slug:catalog>/mis-preview/', views_catalog.CatalogPreviewAPI.as_view(), name='catalog_preview'),
    path('api/danh-muc/<slug:catalog>/conflicts/', views_catalog.CatalogConflictsAPI.as_view(), name='catalog_conflicts'),
    path('api/danh-muc/<slug:catalog>/', views_catalog.CatalogAPI.as_view(), name='catalog_records'),
    path('api/danh-muc/<slug:catalog>/excel/', views_catalog.CatalogExcelAPI.as_view(), name='catalog_excel'),
    # API Endpoints
    path('api/config/diem/', views_cvht.PhienBanCotDiemAPI.as_view(), name='api_config_diem'),
    path('api/config/phuc-khao/', views_cvht.CauHinhPhucKhaoAPI.as_view(), name='api_config_phuc_khao'),
    path('api/configs/', views_cvht.SystemConfigAPI.as_view(), name='api_system_configs'),
    path('api/cau-hinh-danh-gia/', views_cvht.CauHinhDanhGiaHocPhanAPI.as_view(), name='api_cau_hinh_danh_gia'),
    path('api/config/vang-thi/', views_cvht.CauHinhVangThiAPI.as_view(), name='api_config_vang_thi'),
    path('api/config/ngay-nghi/', views_cvht.NgayNghiLeConfigAPI.as_view(), name='api_config_ngay_nghi'),
    path('api/ho-so-vang-thi/<int:pk>/han/', views_cvht.DieuChinhHanHoSoVangThiAPI.as_view(), name='api_dieu_chinh_han_vang_thi'),
    path('api/sinh-vien/quy-che/', views_cvht.CapNhatKhoaQuyCheSinhVienAPI.as_view(), name='api_sinh_vien_quy_che'),
]
