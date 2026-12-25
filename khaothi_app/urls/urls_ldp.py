from ..views.views_component_grades import UnlockReviewAPI
from django.urls import path
from khaothi_app.views import views_ldp, views_closeout, views_semester

app_name = 'ldp'

urlpatterns = [
    path('api/hoan-tat-hoc-ky/', views_semester.SemesterAPI.as_view(), name='semester_close'),
    path('api/mo-khoa-thanh-phan/', UnlockReviewAPI.as_view(), name='mo-khoa-thanh-phan'),
    # Template View
    path('', views_ldp.ldp_view, name='dashboard'),

    path('api/ket-thuc-ky/', views_closeout.ExamCloseoutAPI.as_view(), name='exam_closeout'),
    path('api/luu-tru/<int:pk>/', views_closeout.ExamArchiveAPI.as_view(), name='exam_archive'),

    # API Endpoints
    path('api/ky-thi/phe-duyet/', views_ldp.KyThiPheDuyetAPI.as_view(), name='api_ky_thi_phe_duyet'),
    path('api/phe-duyet/', views_ldp.PheDuyetAPI.as_view(), name='api_phe_duyet'),
    path('api/tien-do-hoc-ky/', views_ldp.SemesterProgressAPI.as_view(), name='semester_progress'),
    path('api/diem-hoc-phan/', views_ldp.BangDiemHocPhanAPI.as_view(), name='api_diem_hoc_phan'),
    path('api/thay-the-coi-thi/', views_ldp.ThayTheCoiThiAPI.as_view(), name='api_thay_the_coi_thi'),
    path('api/diem-thi/cong-bo/', views_ldp.CongBoDiemThiAPI.as_view(), name='api_cong_bo_diem_thi'),
    path('api/phuc-khao/cong-bo/', views_ldp.CongBoPhucKhaoAPI.as_view(), name='api_cong_bo_phuc_khao'),
]
