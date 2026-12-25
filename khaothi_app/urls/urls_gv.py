from ..views.views_component_grades import GradeSheetAPI
from django.urls import path
from khaothi_app.views.views_gv import gv_view, NopDiemAPI, XacNhanCoiThiAPI, DiemThanhPhanAPI, ChotDiemHocPhanAPI

app_name = 'gv'

urlpatterns = [
    path('api/bang-diem-thanh-phan/', GradeSheetAPI.as_view(), name='bang-diem-thanh-phan'),
    path('', gv_view, name='dashboard'),
    path('api/nop-diem/', NopDiemAPI.as_view(), name='api_nop_diem'),
    path('api/diem-thanh-phan/', DiemThanhPhanAPI.as_view(), name='api_diem_thanh_phan'),
    path('api/diem-hoc-phan/chot/', ChotDiemHocPhanAPI.as_view(), name='api_chot_diem_hoc_phan'),
    path('api/xac-nhan-coi-thi/<int:pk>/', XacNhanCoiThiAPI.as_view(), name='api_xac_nhan_coi_thi'),
]
